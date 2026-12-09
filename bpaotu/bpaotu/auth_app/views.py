# -*- coding: utf-8 -*-
"""
OAuth/OIDC views for Auth0 authentication
"""

from django.conf import settings
from django.contrib.auth import login, logout
from django.contrib.auth.models import User
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt
from authlib.integrations.requests_client import OAuth2Session

from urllib.parse import urlencode

import logging
import time
import requests

logger = logging.getLogger('bpaotu')


# Seconds to wait for Auth0 before giving up
OAUTH_REQUEST_TIMEOUT = 10
# How long the profile stored in the session is served before asking Auth0 again
USER_INFO_MAX_AGE = 5 * 60
# After a failed refresh, how long to keep serving the stored profile before trying Auth0 again
USER_INFO_RETRY_AFTER = 60


def get_oauth_session():
    """
    Create a new OAuth2Session instance
    """
    return OAuth2Session(
        client_id=settings.OAUTH_CLIENT_ID,
        client_secret=settings.OAUTH_CLIENT_SECRET,
        redirect_uri=settings.OAUTH_CALLBACK_REDIRECT_URI,
        default_timeout=OAUTH_REQUEST_TIMEOUT,
    )


def refresh_oauth_token_if_needed(request):
    """
    Refresh the stored OAuth access token when it is close to expiry.
    Returns True when the current token is usable or has been successfully refreshed.
    Returns False when no usable token exists.
    """
    token = request.session.get('oauth_token')
    if not token:
        return False

    expires_at = token.get('expires_at')
    if expires_at and time.time() < expires_at - 60:
        return True

    refresh_token_value = token.get('refresh_token')
    if not refresh_token_value:
        logger.warning('No OAuth refresh token available for current session')
        return False

    try:
        session = get_oauth_session()
        refreshed_token = session.refresh_token(
            f"https://{settings.OAUTH_DOMAIN}/oauth/token",
            refresh_token=refresh_token_value,
        )
        request.session['oauth_token'] = refreshed_token
        request.session.modified = True
        request.session.save()
        return True
    except Exception:
        logger.exception('Failed to refresh OAuth access token')
        request.session.pop('oauth_token', None)
        request.session.pop('oauth_user_info', None)
        request.session.pop('oauth_user_info_fetched_at', None)
        request.session.modified = True
        request.session.save()
        try:
            logout(request)
        except Exception:
            pass
        return False


@require_http_methods(["GET"])
def login_view(request):
    """
    Initiate OAuth login flow with Auth0
    """
    session = get_oauth_session()
    
    authorization_url, state = session.create_authorization_url(
        f"https://{settings.OAUTH_DOMAIN}/authorize",
        scope='openid profile email offline_access',
    )
    
    # Store state in session for CSRF protection
    request.session['oauth_state'] = state
    request.session.save()
    
    return redirect(authorization_url)


@require_http_methods(["GET"])
def callback_view(request):
    """
    Handle OAuth callback from Auth0
    Validates the authorization code and creates/updates user
    """

    # Validate state parameter for CSRF protection
    state = request.GET.get('state')
    session_state = request.session.get('oauth_state')

    if not settings.SKIP_SESSION_STATE_CHECK:
        if not state or state != session_state:
            return JsonResponse(
                {"error": "Invalid state parameter"},
                status=403
            )
    
    code = request.GET.get('code')
    error = request.GET.get('error')
    
    if error:
        error_description = request.GET.get('error_description', 'Unknown error')
        return JsonResponse(
            {"error": error, "description": error_description},
            status=400
        )
    
    if not code:
        return JsonResponse(
            {"error": "No authorization code received"},
            status=400
        )
    
    try:
        # Exchange authorization code for tokens
        session = get_oauth_session()
        token = session.fetch_token(
            f"https://{settings.OAUTH_DOMAIN}/oauth/token",
            code=code,
        )
        
        # Get user info from Auth0
        user_info = session.get(
            f"https://{settings.OAUTH_DOMAIN}/userinfo",
            headers={"Authorization": f"Bearer {token['access_token']}"}
        ).json()
        
        # Create or update Django user
        email = user_info.get('email', user_info.get('sub'))
        name = user_info.get('name', email)
        
        user, created = User.objects.get_or_create(
            username=email,
            defaults={
                'email': email,
                'first_name': name.split()[0] if ' ' in name else name,
                'last_name': ' '.join(name.split()[1:]) if ' ' in name else '',
            }
        )
        
        # Update user info if they already existed
        if not created:
            user.email = email
            user.first_name = name.split()[0] if ' ' in name else name
            user.last_name = ' '.join(name.split()[1:]) if ' ' in name else ''
            user.save()
        
        # Store tokens in session
        request.session['oauth_token'] = token
        request.session['oauth_user_info'] = user_info
        request.session['oauth_user_info_fetched_at'] = time.time()
        request.session.save()
        
        # Authenticate and login user
        user.backend = 'django.contrib.auth.backends.ModelBackend'
        login(request, user)
        
        # Redirect to frontend
        return redirect(f"{settings.OAUTH_FRONTEND_URL or '/'}")
        
    except Exception:
        # Log the cause server-side only; exception text can reveal internal details
        logger.exception("OAuth callback failed")
        return JsonResponse(
            {"error": "Authentication failed"},
            status=400
        )


@require_http_methods(["GET", "POST"])
def logout_view(request):
    """
    Logout the user and redirect to Auth0 logout endpoint
    """
    # Clear Django session
    logout(request)
    
    # Redirect to Auth0 logout
    logout_url = f"https://{settings.OAUTH_DOMAIN}/v2/logout?"
    params = {
        'client_id': settings.OAUTH_CLIENT_ID,
        'returnTo': settings.OAUTH_LOGOUT_REDIRECT_URI,
    }
    logout_url += urlencode(params)
    
    return redirect(logout_url)


@require_http_methods(["GET"])
def user_info_view(request):
    """
    Get current user info, served from the session and refreshed from Auth0's
    userinfo endpoint at most every USER_INFO_MAX_AGE seconds
    Requires authentication
    """
    if not request.user.is_authenticated:
        return JsonResponse(
            {"error": "Unauthorized"},
            status=401
        )

    if not refresh_oauth_token_if_needed(request):
        return JsonResponse(
            {"error": "Unauthorized"},
            status=401
        )

    token = request.session.get('oauth_token')
    if not token:
        # User is logged in but no token - return basic info
        return JsonResponse({
            'id': request.user.id,
            "auth_mode": "oauth",
            'username': request.user.username,
            'email': request.user.email,
            'name': request.user.get_full_name() or request.user.username,
        })

    # Auth0 rate-limits /userinfo per user, and the app asks for it on every page
    # load, so serve the copy stored at sign-in and refresh it only occasionally
    user_info = request.session.get('oauth_user_info') or {}
    fetched_at = request.session.get('oauth_user_info_fetched_at', 0)
    if not user_info or time.time() - fetched_at > USER_INFO_MAX_AGE:
        try:
            response = requests.get(
                f"https://{settings.OAUTH_DOMAIN}/userinfo",
                headers={'Authorization': f"Bearer {token['access_token']}"},
                timeout=OAUTH_REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            user_info = response.json()
            request.session['oauth_user_info'] = user_info
            request.session['oauth_user_info_fetched_at'] = time.time()
        except Exception:
            if not user_info:
                logger.exception("Failed to retrieve user info from OAuth provider")
                return JsonResponse(
                    {"error": "Failed to retrieve user info"},
                    status=502
                )
            logger.warning("Failed to refresh user info from OAuth provider; using the stored copy",
                           exc_info=True)
            # Wait before the next attempt, so a rate-limited or slow Auth0 isn't asked on every page load
            request.session['oauth_user_info_fetched_at'] = time.time() - USER_INFO_MAX_AGE + USER_INFO_RETRY_AFTER

    return JsonResponse({
        'id': request.user.id,
        "auth_mode": "oauth",
        'username': request.user.username,
        'email': user_info.get('email'),
        'name': user_info.get('name'),
        'picture': user_info.get('picture'),
        'sub': user_info.get('sub'),  # Auth0 unique ID
    })


@require_http_methods(["GET"])
def check_auth_view(request):
    """
    Check if user is authenticated and return their email and organisations
    Used for frontend Redux auth state initialization via OAuth
    """
    if not request.user.is_authenticated:
        return JsonResponse({
            'authenticated': False,
        }, status=401)

    if not refresh_oauth_token_if_needed(request):
        logout(request)
        return JsonResponse({
            'authenticated': False,
        }, status=401)

    try:
        user_info = request.session.get('oauth_user_info', {})
        # keys:
        # 'sub', 'given_name', 'family_name', 'nickname', 'name', 'picture',
        # 'updated_at', 'email', 'email_verified',
        # 'https://biocommons.org.au/username', 'https://biocommons.org.au/show_migration_welcome'

        email = user_info.get('email') or request.user.email
        
        # For now, hardcode this since we don't have orgs in oauth
        # organisations = user_info.get('organisations', [])
        organisations = [settings.OAUTH_AM_ORGANISATION]
        
        return JsonResponse({
            'authenticated': True,
            'email': email,
            'organisations': organisations,
            'auth_mode': 'oauth',
        })
    except Exception:
        logger.exception("Failed to retrieve auth info")
        return JsonResponse(
            {'error': 'Failed to retrieve auth info'},
            status=500
        )

@require_http_methods(["GET"])
def dev_only_oauth_check_auth(request):
    # Uncomment to simulate user not logged in to CKAN
    # from django.http import HttpResponseForbidden
    # return HttpResponseForbidden()

    organisations = [settings.OAUTH_AM_ORGANISATION]

    response = {
        "authenticated": True,
        "email": settings.OAUTH_DEVELOPMENT_USER_EMAIL,
        "organisations": organisations,
        'auth_mode': 'local',
    }

    return JsonResponse(response)

@require_http_methods(["GET"])
def dev_only_oauth_user_info(request):
    response = {
        "id": 1,
        "auth_mode": "local",
        "username": settings.OAUTH_DEVELOPMENT_USER_EMAIL,
        "email": settings.OAUTH_DEVELOPMENT_USER_EMAIL,
        "name": "Development User",
        "picture": "https://cdn.auth0.com/avatars/du.png",
        "sub": "auth0|dev", # Auth0 unique ID
    }

    return JsonResponse(response)
