# BPA-OTU frontend

React app built with [Vite](https://vite.dev/). It is normally run in Docker. See the top-level [README](../README.md#frontend) for full details.

## Development

The `frontend` service in `../docker-compose.yml` runs the Vite dev server with hot reloading at http://localhost:3000, and proxies API requests to the Django `runserver` container.

```bash
# from the repository root
docker compose up
docker compose logs frontend -f
```

## Scripts

These are defined in `package.json`. The ones that matter most:

- `yarn start`: Vite dev server on port 3000 (what the dev container runs)
- `yarn build`: production build into `build/` (used by the `prod` stage of `Dockerfile`, served by nginx)
- `yarn eslint` / `yarn prettier`: lint and format `src/`
- `npm run container:install` / `npm run container:add -- <pkg>`: run yarn in a Node container to update `package.json` and `yarn.lock` without installing node on the host (see `scripts/container-yarn.sh`)

## Docker targets

`Dockerfile` has three targets, built through `../docker-compose-build.yml`:

- `dev` → `bioplatformsaustralia/bpaotu:frontend-dev`
- `prod` → `bioplatformsaustralia/bpaotu:frontend` (nginx)
- `maintenance` → `bioplatformsaustralia/bpaotu:frontend-maintenance` (standalone maintenance page)
