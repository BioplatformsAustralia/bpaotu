from django.core.cache import caches
from django.conf import settings
from collections import defaultdict
from django.utils.html import escape
from django.utils.safestring import mark_safe

import ckanapi
import mimetypes

import requests
from io import BytesIO
from PIL import Image # Pillow
from django.http import HttpResponseForbidden

import logging
logger = logging.getLogger("bpaotu")


THUMBNAIL_SIZE = 480
CACHE_1DAY = (60 * 60 * 24)
SITE_IMAGE_DATA_TYPE = 'base-site-image'
LOOKUP_TABLE_KEY = 'CKAN_IMAGE_LOOKUP_TABLE'
image_cache = caches['image_results']


# Seconds to wait for CKAN to accept a connection, and then between bytes of
# its response, so that a CKAN server that stops responding can't hang a web
# request, the periodic metagenome update or the end of an ingest
CKAN_REQUEST_TIMEOUT = (10, 120)


class _CKANSession(requests.Session):
    """A session whose requests time out unless they set their own timeout"""

    def request(self, *args, **kwargs):
        kwargs.setdefault('timeout', CKAN_REQUEST_TIMEOUT)
        return super().request(*args, **kwargs)


def make_ckan_remote():
    return ckanapi.RemoteCKAN(
        settings.CKAN_SERVER['base_url'],
        apikey=settings.CKAN_SERVER['api_key'],
        session=_CKANSession())


def _get_image_packages():
    remote = make_ckan_remote()
    return remote.action.package_search(
        q='type:{}'.format(SITE_IMAGE_DATA_TYPE),
        include_private=True,
        rows=100000
    )['results']


def _get_and_verify_resource(package_id, resource_id):
    """
    verify that package_id is of the correct data type,
    and that resource_id is contained within the package

    if these conditions hold, returns the CKAN resource
    otherwise, returns None
    """
    remote = make_ckan_remote()
    package = remote.action.package_show(id=package_id)
    if package['id'] != package_id or package['type'] != SITE_IMAGE_DATA_TYPE:
        return None
    resources = {t['id']: t for t in package.get('resources', [])}
    return resources.get(resource_id)


def _build_lookup_table():
    lookup_table = defaultdict(list)

    EXCLUDE_RESOURCE_FORMATS = {"MD5", "MD5SUM", "CHECKSUM"}

    def has_latlng_and_images(package):
        return 'latitude' in package and 'longitude' in package \
            and 'resources' in package and len(package['resources']) > 0

    for package in filter(has_latlng_and_images, _get_image_packages()):
        coord = (package['latitude'], package['longitude'])

        filtered_resources = []
        for resource in package.get('resources', []):
            fmt = (resource.get('format') or '').strip().upper()
            name = (resource.get('name') or '').lower()
            url = (resource.get('url') or '').lower()

            # Exclude known non-image resource formats or files (e.g. md5 checksums)
            if fmt in EXCLUDE_RESOURCE_FORMATS:
                logger.debug("Excluding resource by format: %s (%s)", resource.get('id'), fmt)
                continue
            if name.endswith('.md5') or url.endswith('.md5'):
                logger.debug("Excluding resource by extension: %s", resource.get('id'))
                continue

            # Passed basic exclusion checks -> include
            filtered_resources.append({
                'package_id': package['id'],
                'resource_id': resource['id'],
            })

        if filtered_resources:
            lookup_table[coord] += filtered_resources

    return dict(lookup_table)


def get_site_image_lookup_table():
    '''
    Get lookup table of all images in CKAN from cache,
    or alternatively build it and add it to the cache.
    '''

    lookup_table = image_cache.get(LOOKUP_TABLE_KEY)
    if lookup_table:
        return lookup_table
    lookup_table = _build_lookup_table()
    image_cache.set(LOOKUP_TABLE_KEY, lookup_table, CACHE_1DAY)
    return lookup_table


def resize_image(content):
    with Image.open(BytesIO(content)) as img_obj:
        # Resizing an image while maintaining aspect ratio:
        # https://stackoverflow.com/questions/24745857/python-pillow-how-to-scale-an-image/24745969
        maxsize = (THUMBNAIL_SIZE, THUMBNAIL_SIZE)
        img_obj.thumbnail(maxsize, Image.Resampling.LANCZOS)
        # Needed fix for some cases with Alpha channel
        img_obj = img_obj.convert('RGB')

        with BytesIO() as img_buf:
            img_obj.save(img_buf, format='JPEG')
            img_data = img_buf.getvalue()
    return img_data

svg_template = """<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<svg version="1.1" xmlns="http://www.w3.org/2000/svg"
    baseProfile="full"  width="700" height="80">
  <rect width="100%" height="100%" fill="red" />
  <text x="10" y="40" font-size="20" text-anchor="left" fill="white">{}</text>
</svg>
"""

def text_to_svg(text):
    return mark_safe(svg_template.format(escape(text)))

def fetch_image(package_id, resource_id):
    # security: we do not want this API endpoint to be used to retrieve
    # any data that is not a BASE site image.
    content_type = None
    try:
        resource = _get_and_verify_resource(package_id, resource_id)
        if resource is None:
            raise HttpResponseForbidden()
        img_url = resource['url']
        content_type, _ = mimetypes.guess_type(img_url)
        if content_type is None:
            return (None, content_type)

        r = requests.get(img_url, headers={'Authorization': settings.CKAN_SERVER['api_key']},
                         timeout=CKAN_REQUEST_TIMEOUT)
        response_content_type = r.headers.get('content-type', '') or content_type
        if not response_content_type.startswith('image/'):
            logger.info("Skipping non-image response from CKAN: %s (%s)", img_url, response_content_type)
            return (None, response_content_type)

        img_data = resize_image(r.content)
        content_type = response_content_type
    except Exception:
        # The cause is logged above; exception text (e.g. CKAN URLs) is not shown to users
        logger.error("Can't serve thumbnail image", exc_info=1)
        img_data = text_to_svg("Image unavailable").encode('utf8')
        content_type = "image/svg+xml"
    return (BytesIO(img_data), content_type)
