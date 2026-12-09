# Bioplatforms Australia - Operational taxonomic unit (OTU) query system

BPA-OTU is a web-based portal into Operational Taxonomic Unit (OTU) data, developed to access data produced for the [Australian Microbiome Initiative](https://www.australianmicrobiome.com/).

## System overview

The project consists of these core components:

- The backend is implemented in [Django](https://www.djangoproject.com/), but uses [SQLAlchemy](https://www.sqlalchemy.org/) for most database operations.
  - Background jobs are handled by a [Celery](https://docs.celeryq.dev) instance

  - Both the Celery broker and result backend are handled by a [Redis](https://redis.io/) instance

- The frontend is implemented in [React](https://reactjs.org/), built with [Vite](https://vite.dev/), and uses [Plotly](https://plotly.com/javascript/) for charts and [Leaflet](https://leafletjs.com/) for maps.

- The data are stored in a Postgres database, which is populated from a set of files by an ingest operation (see below).
  - The ingest process depends on another Bioplatforms Australia project called `bpa-ingest` which is [maintained externally](https://github.com/BioplatformsAustralia/bpa-ingest).

  - Some ancillary data is fetched using the Python `ckanapi` periodically (sample metagenome data) and during operation (sample site images).

All components (including the frontend) run in separate Docker containers and are orchestrated using Docker Compose (the `docker compose` plugin, not the legacy `docker-compose` binary).

The production instance is hosted at https://data.bioplatforms.com/

Authentication and access to the data are free via [BioCommons Access](https://www.biocommons.org.au/access)

Deployment into production from github is performed by [Bioplatforms Australia](https://bioplatforms.com/) using [CircleCI](https://circleci.com/)

### Notes on Dependencies

#### bpa-ingest

- The version of `bpa-ingest` used is maintained in the `requirements/runtime-requirements.txt` file. When the AM metadata schema is updated, the `bpa-ingest` repository requires changes. These changes will be associated with a git tag by the `bpa-ingest` team for the new version. The entry in `runtime-requirements.txt` must be updated to use the version at this new tag. Note: This dependency was handled previously as a git submodule.

#### ckanapi

- The docker containers (at least `runserver` and `celeryworker`) need to run with a valid CKAN_API_KEY environment variable (see `./.env_local.example` and `./docker-compose.yml`).

## Dockerfiles

There are two Dockerfiles:

- `./Dockerfile` defines the backend build stages (`dev` and `prod`) as well as the background `worker`.
- `./frontend/Dockerfile` defines the frontend build stages (`dev`, `prod` and `maintenance`). See [Frontend](#frontend) below.

All images are built via the services in `docker-compose-build.yml`.

- In _development_ mode, the frontend container runs the Vite dev server (port 3000), which serves the React assets and proxies API requests through to Django `runserver` (port 8080).

- In _production_ mode, the frontend container runs nginx, which serves the built React assets and proxies API requests through to uWSGI in the `runserver` container (`UPSTREAM_URL`, default `http://runserver:9000`).

- In _production_ mode, the system requires that the browser session be logged in to the configured OAuth instance (see settings.py). This is an administrative restriction, and the system doesn't require authentication for functionality.

Separate compose files are supplied for running the project in development and production modes.

- `docker-compose.yml` as is runs in development mode
  - e.g. `docker compose up`

- `docker-compose.prod.yml` runs in production mode locally
  - e.g. `docker compose -f docker-compose.prod.yml up`

The `docker-compose.yml` for the real production server is managed externally.

### Development

This mode builds images that are intended for local development work. Development mode allows features such as hot-reloading for both Django and React.

Everything, including the frontend, is run in a docker container. The frontend is accessible at http://localhost:3000 and Django directly at http://localhost:8080.

```
docker compose -f docker-compose-build.yml build dev worker frontend-dev
docker compose up
```

There is no need to run `yarn start` on the host.

### Preview machine

A shared preview machine runs the development build exactly as above, so code fixes can be previewed without rebuilding images. The only differences are configuration:

- Put the host reverse proxy `frontend/nginx/reverse-proxy.conf` in front of it for TLS, with `proxy_pass http://127.0.0.1:3000;` (the Vite dev server) and `server_name` set to the machine's hostname.
- Set `VITE_ALLOWED_HOSTS` in `.env` to that hostname (comma separated for several). Vite otherwise blocks requests whose Host isn't localhost or an IP.
- In `.env_local`, set `ENABLE_AUTH=0` so no OAuth configuration is needed. Every visitor is then logged in as the development user, and `DEBUG` error pages show tracebacks, so keep the machine on the internal network (or restrict access with `allow`/`deny` in the reverse proxy).
- Point `MAIL_SERVER_HOST`/`alert_email` somewhere harmless and don't use production secrets.
- Set `INSTANCE_NAME=<name>` and `DOWNLOAD_INFO_NOTE=1` in `.env_local` so that the `info.txt` in download packets (tabular, comparison and BLAST exports) ends with `Generated on <name>`. Other non-production instances can do the same with their own name (set on both the web app and the worker). `INSTANCE_NAME` does nothing on its own, so production can set it and leave `DOWNLOAD_INFO_NOTE` at its default of `0`.

### Production

In production deployments, the TLS termination is performed by an external reverse proxy, so the production container listens on HTTP only.

The production build can still be tested locally by using a reverse-proxy running on the host. An example reverse-proxy nginx config can be found at `frontend/nginx/reverse-proxy.conf` (the same config is used for the dev build on a preview machine, see below; only the `proxy_pass` upstream differs). To test HTTPS, use `mkcert` to generate self-signed certs for testing the production deployment, placing them in the location expected by the reverse proxy config.

The build is handled by the `circleci-prodbuild.sh` script, but can be summarised as:

```
docker compose -f docker-compose-build.yml build prod worker frontend
```

To run the production images locally, create `./.env_prod` (same keys as `.env_local`, which it replaces) and use the prod compose file alone:

```
docker compose -f docker-compose.prod.yml up
```

The frontend is then served on http://127.0.0.1:8080 (put the reverse proxy in front of it to test TLS).

> Do not include `docker-compose.yml` here, because that file mounts the local repo into `/app` for hot-reloading in development mode. In prod mode that mount will overwrite the image contents (e.g. will cause `Permission denied` on `/app/docker-entrypoint.sh`).

### Frontend

The frontend `Dockerfile` supports building both development and production containers for the frontend. This keeps the CircleCI/prod build behaviour unchanged while making it easy to build a "local prod" image for development.

This is made possible with the different build targets in `docker-compose-build.yml`:

- `frontend` for production, running on nginx
- `frontend-maintenance` for the standalone maintenance page
- `frontend-dev` for development, running on the Vite dev server with hot reloading (used by the `frontend` service in `docker-compose.yml`)

The maintenance image is built and pushed by CircleCI only when a Git tag beginning with `maintenance-` is pushed (for example, `maintenance-2026-11-17`). This runs the maintenance-only build path and publishes `bioplatformsaustralia/bpaotu:frontend-maintenance`; normal version-tagged releases do not build it. To update the maintenance image, push a new `maintenance-*` Git tag at the desired commit. No local Docker Hub access is needed.

In both modes, the only page served by Django itself is the ingest log (viewable at /ingest).

### DB Volume backup

Running an ingest drops and recreates the schema every time -- meaning that existing ingested data is lost when performing a new ingest. Since a full ingest can take many (~5) hours, this is a bit annoying when testing the ingest code, and afterwards wanting to go back to having all the data available locally.

The following docker commands allow the dbdata volume to be backed up and restored easily, so that a full ingest can be saved while testing ingest code. These commands save the data uncompressed since (de)compressing it takes a very long time. As a result the backup file is quite large (50GB), but it only takes a few minutes to backup/restore.

```
docker compose -f docker-compose.yml -f docker-compose.backup.yml run --rm backup
docker compose -f docker-compose.yml -f docker-compose.backup.yml run --rm restore
```

## Development environment setup

### Backend (Django) and containers

- Install Docker Engine and the Docker Compose plugin by following the instructions on the [Docker website](https://docs.docker.com/compose/install/)

- Generate `./.env_local`. This should contain `KEY=value` lines. See `./.env_local.example` for keys.
  - Note that `.env_local` is used to supply environment variables to the backend running in a docker container. Don't confuse this with the `.env*` files that Vite can read from `./frontend` to supply environment variables to the frontend. [More info](https://vite.dev/guide/env-and-mode)
  - It must have a valid `CKAN_API_KEY` so that site images and sample metagenome data can be fetched during development. You can use your personal `CKAN_API_KEY` in the development environment. This key can be found on the profile page after logging on to the bioplatforms.com data portal.

  - It must have a valid `BPA_BPAINGEST_DOWNLOADS_PASSWORD` for the ingest process.

  - Ensure that other keys have a value set so the page will work (dummy values are fine).
  - Worth mentioning is the `SKIP_WARMCACHE` key. If this is set to `yes` then the cache warming steps will be skipped when the server is started, which is very helpful for development, as this process can take a couple of hours.

  - If testing OAuth then the relevant keys must be provided. Otherwise set `ENABLE_AUTH=0` to bypass this locally and be logged in as a development user.

- Generate `./.env`. This should contain `KEY=value` lines. See `./.env.example` for keys.
  - Note that `.env` is used by Docker Compose to substitute variables in the compose files, which are then passed to the relevant containers. This way sensitive information is not included in `docker-compose.yml`.

  - This must have valid values for: `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` and `REDIS_PASSWORD`.

- Build the docker images

  `docker compose -f docker-compose-build.yml build dev worker frontend-dev`

- Start all of the containers. Check comments in the `docker-compose.yml` file for ways to facilitate easier development. Worth mentioning are the `.:/app` bind-mount for the runserver service, so that the server restarts automatically with changed code during development, and the `./frontend/src` and `./frontend/public` bind-mounts for the frontend service, so that Vite hot-reloads changes to the React app.

  The celeryworker service bind-mounts `./bpaotu` and runs under `watchmedo auto-restart`, so the worker (and celery beat) restarts when Python code changes. This is a warm shutdown: a task that is running when a file changes gets 30 seconds to finish before it is killed. `watchdog` must be installed in the worker image, so rebuild the worker image (see above) if `docker compose up` reports that `watchmedo` is not found.

  Published ports (`db` 5432, `runserver` 8080 and 8888, `frontend` 3000) are bound to `127.0.0.1` only. Docker-published ports bypass host firewalls, so binding to all interfaces would expose the database (with its default credentials) to the network. To reach the app on a remote machine, use an SSH tunnel (e.g. `ssh -L 3000:localhost:3000 <host>`) or a reverse proxy on that host.

  `docker compose up`

  There are 5 containers: runserver, db, cache, celeryworker, frontend

  This will start the docker containers attached to the current terminal process. Logs will be written to the terminal screen.

- If you want the containers to persist running after closing the terminal, start the containers with the `-d` argument:

  `docker compose up -d`

  And then manage the containers with usual docker commands, e.g. `docker compose ps`, `docker compose stop`, `docker compose start`; and monitor the logs with `docker compose logs`, `docker compose logs runserver`, `docker compose logs celeryworker` or `docker compose logs frontend` as appropriate

- Troubleshooting:

  If the local machine already has a postgresql server instance it will need to be stopped, since the ports will conflict (`sudo service postgresql stop`)

  The `runserver` service bind-mounts `/data/MAGS` from the host for MAG downloads. If that directory doesn't exist Docker will create it (owned by root); MAG file downloads won't work without the files, but nothing else is affected.

### Ingest

Once the BE is operational it's possible to do a data ingest. This is described in detail in the _Input data description_ section. For quick reference:

`/path/to/bpaotu` is the app root (i.e. where docker-compose.yml is)

- Extract the ingest archive to a mounted volume, e.g. `/path/to/bpaotu/data/dev`

  `tar -zxvf </path/to/dataarchive.tar.gz> -C /path/to/bpaotu/data/dev`

- Update the sample contextual database for the import

  `cp /path/to/bpaotu/data/dev/$ingest_dir/db/AM_db_* /path/to/bpaotu/data/dev/amd-metadata/amd-samplecontextual/`

- Run the otu_ingest management task on the app container

  ```
  docker compose exec runserver bash
  /app/docker-entrypoint.sh django-admin otu_ingest $ingest_dir $yyyy-mm-dd --use-sql-context --no-force-fetch
  ```

  Where:
  - `$ingest_dir` is the directory of the extracted ingest archive (note: tab complete will work here)
  - `$yyyy-mm-dd` is the date of the ingest (i.e. today's date)

  Optionally add `--unlogged-load` to reduce the amount of write-ahead log (WAL) written by the ingest, and to make it faster. This is recommended where WAL is archived and disk space is limited. See "Additional arguments" in the _Input data description_ section.

### Frontend (React)

The frontend runs in a Docker container (the `frontend` service), so there is no need to install node/yarn (development) or nginx (production\*) on the host, or to run `yarn start` separately. \*Although see the note about a reverse proxy for testing TLS above

Changes under `./frontend/src` and `./frontend/public` (and to `vite.config.ts`) are picked up automatically via bind-mounts. Changes to other files, such as `package.json`, `index.html` or `tsconfig.json`, require the image to be rebuilt (see below).

In development, to see the output of the Vite dev server and view the logs:

`docker compose logs frontend -f`

To update existing packages or install new packages, the ./frontend/package.json and ./frontend/yarn.lock files both must be updated.

To avoid installing `yarn` or `npm` on the host, `yarn` can be run inside a Node container. A small helper script is included at `frontend/scripts/container-yarn.sh`, which can be executed manually, or by using the npm scripts in `frontend/package.json` to call it. These run Yarn in a container, update `package.json` and `yarn.lock`, and fix file ownership so the files are writable.

The script mounts the current directory, so it must be run from the `frontend/` directory. Regenerate the lockfile after editing `package.json`:

```bash
cd frontend
./scripts/container-yarn.sh install
# or
npm run container:install
```

Add a package (this updates both `package.json` and `yarn.lock`):

```bash
cd frontend
./scripts/container-yarn.sh add <package>@<version-or-tag>
# or
npm run container:add -- <package>@<version-or-tag>
```

Commit both `frontend/package.json` and `frontend/yarn.lock` after running these commands.

To rebuild the frontend image and update the current locally running instance (e.g. after changing dependencies)

```
docker compose build frontend
docker compose up -d --force-recreate frontend
```

Check with this:

```
docker compose exec frontend sh -lc 'cd /frontend && node -p "require(\"lodash/package.json\").version"'
```

### KronaTools

KronaTools is used for some visualisations. In production, KronaTools is installed to the /app directory in the container during the production build. This doesn't work in the development container as /app is mounted to the code directory. To get around this, install KronaTools directly in the code directory to ./krona (this path is included in the .gitignore file, so it's not committed to the repository). It will then be accessible at /app/krona by the development container.

`/path/to/bpaotu` is the app root (i.e. where docker-compose.yml is)

```
cd /path/to/bpaotu

git clone https://github.com/marbl/Krona.git ./krona
cd krona
git checkout v2.8.1
cd KronaTools
./install.pl --prefix ./
```

Not installing KronaTools won't cause the development environment to fail, but it will raise errors when trying to produce Krona plots.

### jupyter notebook

The jupyter and ipython are included in the dev-requirements so that a jupyter notebook can be run in the Django app environment.

- The default jupyter port (8888) is already exposed on the runserver service in `docker-compose.yml` (on `127.0.0.1` only)

- Run the jupyter notebook server in the container. This will use the home directory of the runserver container as the notebook directory.

  ```
  docker compose exec runserver bash
  jupyter notebook --ip=0.0.0.0 --port=8888 --no-browser --allow-root
  ```

- Open the URL given on the host machine

#### Sample Comparison Example Code

When users download results from the Sample Comparison tool, the downloaded file includes example code (in Python and R) for processing the results locally. To edit the notebooks that have the code examples, the following notebook directory must be selected instead:

`jupyter notebook --ip=0.0.0.0 --port=8888 --no-browser --allow-root --notebook-dir=/app/bpaotu/bpaotu/resources/`

Note that the code examples reference the JSON data files relative to the directory of the code example, since this is how they are packaged up for user download. To develop with these notebooks, it is necessary to copy the relevant files to the resources/examples directory. For this reason, the .gitignore includes an entry for \*.json files in this directory so that they can be placed there in a development environment without being committed to the repository.

To convert the notebooks to updated example code files:

```
docker compose exec runserver bash
python /app/bpaotu/manage.py export_comparison_examples
```

These should be committed to the repository so that they are available for download in production.

### Email Server

To test email functionality, either run and configure a local postfix server, or just run [mailpit](https://github.com/axllent/mailpit) in a Docker container and connect it to the shared Docker network:

```
docker run -d \
  --restart unless-stopped \
  --name=mailpit \
  -p 8025:8025 \
  -p 1025:1025 \
  axllent/mailpit

docker network connect bpaotu_default mailpit
```

Then set the relevant environment variables:

```
MAIL_SERVER_HOST=mailpit
MAIL_SERVER_PORT=1025
```

The emails sent by the app will now be captured and viewable here:

```
http://localhost:8025/
```

## Input data description

BPA-OTU loads input data to generate a PostgreSQL schema named `otu`. The importer functionality completely erases all previously loaded data, so there is no need for it to manage updating existing data.

Three categories of file are ingested:

- contextual metadata (extension: `.xlsx` for Excel file [default] or `.db` for SQLite DB)
- taxonomy files (extension: `.taxonomy`)
- OTU abundance tables (extension: `.txt`)

Note that `/data/dev` is a mount point in a Docker container. See `./docker-compose.yml`

By default the contextual metadata will be downloaded during the ingest operation, or it can be provided as either a sqlite database or an Excel spreadsheet

```
./data/dev/amd-metadata/amd-samplecontextual/*.db # sqlite database
./data/dev/amd-metadata/amd-samplecontextual/*.xlsx # Excel spreadsheet
```

See "Additional arguments" below for more context on these.

Abundance and taxonomy files must be placed under a base directory for the particular ingest `$dir`, which is under the mount point for the Docker container, structured as follows:

```
./data/dev/$dir/$amplicon_code/*.txt.gz
./data/dev/$dir/$amplicon_code/*.$classifier_db.$classifier_method.taxonomy.gz
```

`$classifier_db` and `$classifier_method` describe the database and method used to generate a given taxonomy. They can be arbitrary strings.

The ingest is then run as a Django management command. To run this you will need to shell into the runserver container

```console
cd ~/bpaotu # or wherever docker-compose.yml lives

docker compose exec runserver bash

## Either ingest using local sqlite db file for contextual metadata...
root@05abc9e1ecb2:~# /app/docker-entrypoint.sh django-admin otu_ingest $dir $yyyy_mm_dd --use-sql-context --no-force-fetch

## or download contextual metadata and use that:
root@420c1d1e9fe4:~# /app/docker-entrypoint.sh django-admin otu_ingest $dir $yyyy_mm_dd
```

`$dir` is the base directory for the abundance and taxonomy files (as viewed by the runserver container).

`$yyyy_mm_dd` is the ingest date; e.g. 2022-01-01

**Example usage:**

Get data file, unarchive and copy data to ./data/dev, and ingest data using a particular date:

```console
cd ./data/dev
tar -xvzf </path/to/dataarchive.tar.gz> ./

cd ~/bpaotu # or wherever docker-compose.yml lives
docker compose exec runserver bash
/app/docker-entrypoint.sh django-admin otu_ingest AM_data_db_submit_202303211107/ 2023-11-29 --use-sql-context --no-force-fetch
```

Additional arguments:

**NOTE**: the order is important if supplying both `--use-sql-context` and `--no-force-fetch`

- `--use-sql-context`: Add this to use contextual metadata file in format of a SQLite DB instead of XLSX file (default: use XLSX file)
- `--no-force-fetch`: Add this to avoid fetch of contextual metadata file from server and instead use the one available in local folder (default: fetch from server)
- `--unlogged-load`: Add this to load the largest tables as `UNLOGGED`, so that loading them writes almost no write-ahead log (WAL) (default: load them as normal, logged tables). After the materialized view is refreshed, a "Set tables logged" phase makes them normal tables again, so they are crash safe, backed up and replicated.
  - Use this where WAL is archived or replicated and the disk could fill up during an ingest. It is also faster. As an example, a full ingest on a development machine (`wal_level=replica`, `max_wal_size=1GB`) wrote 46.8 GB of WAL in 128 minutes with this argument, and 438.6 GB in 221 minutes without it. The difference depends on the PostgreSQL settings, particularly `max_wal_size`. The WAL written by each phase is logged at the end of the ingest.
  - It does not avoid WAL completely: with `wal_level=replica` or above, refreshing the materialized view and setting the tables logged again both write a lot of WAL (about 24 GB and 22 GB of the 46.8 GB above), close together near the end of the ingest.
  - Setting a table logged needs an exclusive lock on it and waits for any open transaction using it, so stop the celery worker and avoid using the app during the ingest. It also rewrites each table, so it temporarily needs enough free space for a second copy of the largest one.
  - If the ingest fails before the tables are set logged again, they stay `UNLOGGED`, and PostgreSQL empties them if it crashes. Run the ingest again in this case.

### Contextual Metadata

This file describes sample specific metadata. The current schema of the contextual metadata can be found [here](https://github.com/AusMicrobiome/contextualdb_doc/).

### Taxonomy files

A gzip-compressed tab-delimited file with extension `.taxonomy.gz`

The first row of this file must contain a header. The required header fields are:

```tsv
#OTU ID\tkingdom\tphylum\tclass\torder\tfamily\tgenus\tspecies\tamplicon\ttraits
```

or

```tsv
#OTU ID\tkingdom\tsupergroup\tdivision\tclass\torder\tfamily\tgenus\tspecies\tamplicon\ttraits

```

Each column value is an arbitrary character string, with the following restrictions:

- \#OTU ID: a string describing the OTU (GATC string, md5sum or string prefixed with mxa\_)
- kingdom...species: taxon as a text string, e.g., d_Bacteria
- amplicon: text string (e.g. 16S, A16S, 18S, ITS, ...)
- traits: text string (multiple traits are comma separated)

NB: Taxonomic ranks must be forward filled with last known field assignment if empty (e.g. d\_\_bacteria, d\_\_bacteria_unclassified, d\_\_bacteria_unclassified, d\_\_bacteria_unclassified, d\_\_bacteria_unclassified, d\_\_bacteria_unclassified, d\_\_bacteria_unclassified)

Example:

```console
$ zcat data/dev/202203050842/16S/16S_PWSW_seqs_listSET_OTU_taxon_20220304_withAMPLICON_FAPROTAXv124.silva132.SKlearn.taxonomy.gz  | head -4
#OTU ID confidence  kingdom phylum  class order family  genus species amplicon  traits
GATTGGCTCACGGACGCAAAACCACCAAAAAACACGTGACGTTACTGGTTGTCCGTCCTTTTGGTTTTTTTGCCCTTCTATGGTAATGCTATGAGTGCTTTTTGCAAAATGCTGCTCTGGGATTCGCTCCCGAACGCAACGCGCTACCTATTACTACTATCATAATTACATCACGCAAATTCAGGAGCTCATCAATGGTGAGCCAGCCAAGTTCATTCAAGATAGGTGAAATATGATCAAATTTCTTAGTATTAGTCAAAATACGGGCAGCAAAATTTTGTATAAGTTGTAGTTTATGAACATTATCCTTTGAAGTCCCAGACCATACAGTAGAACAGTAAAATAATTTACTAAAAACTAGTGAATTCAAAATGGTGTTCAATACCTCTCTAGAAAATAGGTGACGGACTCTATTTACTTGACATAAAGTAGATAAAAGGGAAGAACTAAGTGATGTAACGTAGTCATTAAAGTTAAAGTTCGAGTCTAGCAGAAGCCACGGGTTTTAACTCTTGACCAAGAAAAGGCACAGTGACATCTGGGAGCTGAGATAGGAGCTGTCTTACTCCGAA  0.4340600531226606  d__Unassigned d__Unassigned_unclassified  d__Unassigned_unclassified  d__Unassigned_unclassified  d__Unassigned_unclassified  d__Unassigned_unclassified  d__Unassigned_unclassified  27f519r_bacteria
AACGAACGCCGGCGGCGTGCTTAACACATGCAAGTCGAACGCGAAAGCCTGGGCAACTGGGCGAGTAGAGTGGCGAACGGGTGAGTAATACGTGAGTAACCTGCCCTTGAGTGGGGAATAACTCCTCGAAAGGGGAGCTAATACCGCATAAGACCACGACCCCGATGGGAGTTGCGGTCAAAGGTGGCCTCATGCACCAGAGCGTTTGGGCACAGATTCTGCGTGCCGGAAAAGAATCTGTACCCCAGCGCTTTGTCAGTGAAGCTATCGCTTGAGGAGGGGCTCGCGGCCCATCAGCTAGTTGGTAGGGTAATGGCCTACCAAGGCGACGACGGGTAGCTGGTCTGAGAGGACGACCAGCCACACGGGAATTGAGAGACGGTCCCGACTCCTACGGGAGGCAGCAGTGGGGAATCTTGGGCAATGGGGGAAACCCTGACCCAGCGACGCCGCGTGGGGGATGAAGGCCTTCGGGTTGTAAACCCCTGTTCGGTGGGACGAACATCTTCCCATGAACAGTGGGAAGATTTGACGGTACCACCAGAGTAAGCCCCGGCTAACTCCGTGC  0.9999802845765206  d__Bacteria d__Bacteria_unclassified  d__Bacteria_unclassified  d__Bacteria_unclassified  d__Bacteria_unclassified  d__Bacteria_unclassified  d__Bacteria_unclassified  27f519r_bacteria
GATGAACGCTGGCGGCGTGCTTAACACATGCAAGTCGAACGGTAACAGGCTTTCACTGTTTACTGCTCTTCTTTCGATATGGAGCAAAGGTTTTCCAAACCTTATTCCTAACGGAGGAGTATCATCTCGTACTTTGACCTAGTCAAGATACGAAATGTAGAGAAGTGAAGAGTGAAAGTGCTGACGAGTGGCGGACGGCTGAGTAACGCGTGGGAACGTGCCCCAAAGTGAGGGATAAGCACCGGAAACGGTGTCTAATACCGCATATGATCTTCGGATTAAAGCAGAAATGCGCTTTGGGAGCGGCCCGCGTTGGATTAGGTAGTTGGTGAGGTAAAGGCTCACCAAGCCGACGATCCATAGCTGGTCTGAGAGGATGACCAGCCAGACTGGAACTGAGACACGGTCCAGACTCCTACGGGAGGCAGCAGTGAGGAATCTTCCACAATGGGCGAAAGCCTGATGGAGCAACGCCGCGTGCAGGATGAAGGCCTTAGGGTCGTAAACTGCTTTTATTAGTGAGGAATATGACGGTAACTAATGAATAAGGGTCGGCTAACTACGTGC 0.8979041295444753  d__Bacteria p__Patescibacteria  c__Saccharimonadia  o__Saccharimonadales  f__Saccharimonadales  g__Saccharimonadales  g__Saccharimonadales_unclassified 27f519r_bacteria
```

### Abundance files

A gzip-compressed tab-delimited file with the extension `.txt.gz`

The first row is a header, with the following format:

```tsv
#OTU ID\tSample_only\tAbundance\tAbundance_20K
```

Each column has the following format:

- `#OTU ID`: text string, corresponding to the strings in the taxonomy file
- `Sample_only`: the identifier for the sample ID for which this column specifies abundance
- `Abundance` (floating point) : the abundance of the OTU in the sample
- `Abundance_20K` (integer): the abundance of the OTU in the sample after
  randomly sub-sampling 20,000 reads.

Missing values for `Abundance` or `Abundance_20K` are indicated by empty
strings. `Abundance` can be the last field on the line if `Abundance_20K` is
missing.

Example:

```tsv
#OTU ID Sample_only Abundance Abundance_20K
AAAAGAAGTAAGTAGTCTAACCGCAAGGAGGGCGCTTACCACTTTGTGATTCATGACTGGGG  21646 17
AAAAGAAGTAAGTAGTCTAACCGTTTACGGAGGGCGCTTACCACTTTGTGATTCATGACTGGGG  21653 14
AAAAGAAGTAGATAGCTTAACCTTCGGGAGGGCGTTTACCACTTTGTGATTCATGACTGGGG  21644 70  2
```

### MAGs

#### Table

The .bintable files should be placed in a MAG directory under the ingest directory, i.e. the same base directory for the abundance and taxonomy files. They will then be ingested and displayed on the MAGs page.

The expected format is tsv and the expected columns are:

- mag_id (String, must be unique)
- sample_id (Integer)
- method (String)
- tax (String, can be blank)
- tax_16s (String, can be blank)
- tax_gtdb (String, can be blank)
- length (Integer)
- gc_perc (Float)
- num_contigs (Integer)
- disparity (Float)
- completeness (Float, can be blank)
- contamination (Float, can be blank)
- strain_het (Float, can be blank)
- coverage (Float)
- tpm (Float)
- quality (Float, can be blank)
- completeness_checkM2 (Float, can be blank)
- contamination_checkM2 (Float, can be blank)
- contig_n50_checkM2 (Integer, can be blank)
- quality_checkM2 (Float, can be blank)

Note that for "Completeness", "Contamination" and "Quality" one of the checkM and checkM2 values must be present. The unqualified titles are checkM values.

The MAG part of the ingest can be run by itself by using the --only-mags-bintable flag, e.g.

`/app/docker-entrypoint.sh django-admin otu_ingest ingest/AM_data_db_submit_202601151230/ 2026-03-05 --only-mags-bintable`

#### Download files

Configure the `MAGS_BASE_DIR` environment variable to the location of the MAG files.

Files for each MAG should be organised under a subdirectory for the unique MAG ID and adhere to the following naming convention (for the part after the MAG ID):

```
- "antismash": "-antismash.zip",
- "cog": ".cog.gz",
- "fa": ".contigs.fa.gz",
- "gff": ".gff.gz",
- "gtdbtk": "_gtdbtk.summary.tsv.gz",
- "kegg": ".kegg.gz",
- "orf.faa": ".orf.faa.gz",
- "orf.fa": ".orf.fa.gz",
- "orftable": ".orftable.gz",
- "pfam": ".pfam.gz",
```

e.g. for a MAG ID of "35988_maxbin.020" and the "gtdbtk" file type the file should be under a directory called "35988_maxbin.020" and named "35988_maxbin.020_gtdbtk.ar53.summary.tsv.gz"

## Database

### Database visualisation

To generate an SVG diagram of the database schema, install the `postgresql-autodoc` and `graphviz` packages (Ubuntu), and then run:

```
PGPASSWORD=$db_password postgresql_autodoc -d webapp -h localhost -u webapp -s otu
dot -Tsvg webapp.dot > webapp.svg
```

### Interactive CLI

Run `psql` on the db container and log in with the webapp role:

```
docker compose exec db psql -U webapp
```

Then set the search path to the "otu" schema at the psql prompt:

```
webapp=# SET search_path TO otu;
SET
```

Now it's possible to inspect and run queries on the ingested data. Note that some tables unrelated to ingest data, such as the logged metagenome requests, are on the `public` schema.

## Testing

### Ad-hoc

There is a script to test the output of the `OTU and Contextual Download` feature. This counts and displays the number of unique OTU hashes in the OTU.fasta file, the number of unique Sample IDs in the contextual.csv file, and for each domain .csv file, counts and displays the number of unique OTU hashes and unique Sample IDs. The results can then be inspected to ensure they are as expected for the given search.

To run, download a search, extract the results to a directory, cd to that directory and run the script:

`. /path/to/bpaotu/test/verify-otu-contextual-export.sh`

### Automated

There are no automated tests

## Versioning and releases

The version is set in `bpaotu/bpaotu/_version.py`. It must be a valid [PEP 440](https://peps.python.org/pep-0440/) version, or `pip install /app/bpaotu` fails during the image build with `InvalidVersion`. For example, `1.55.25.dev1` and `1.55.25` are valid, but `1.55.24.fix1` is not.

Pushing a Git tag builds and pushes the images to Docker Hub through CircleCI, using the tag as the image tag (`bpaotu:<tag>`, `bpaotu:frontend-<tag>` and `bpaotu-worker:<tag>`). Keep the Git tag and `_version.py` the same.

### Development build version order

A `.devN` version comes _before_ the release it leads up to:

```
1.55.25.dev1 < 1.55.25.dev2 < 1.55.25.dev3 < 1.55.25
```

This is the general process:

1. Create a feature branch from `master`
2. To make a dev test build, set `_version.py` to the next version with a `.devN` suffix, e.g. if currently released version is `1.55.25` then tag and push with the version `1.55.26.dev1` to build, and test that version
3. Bump the suffix as needed if testing again, eg. `.dev2`, `.dev3`, etc.
4. When the branch is ready, make its last commit set `_version.py` to the release version without the suffix, e.g. `1.55.26`.
5. Squash and merge the branch into `master`.
6. Tag the merge commit on `master` with the release version (`1.55.26`) and push the tag to build the release images
7. Delete the `.devN` Git tags, locally and on GitHub

Once `1.55.26` is released, the next change (including a hotfix) starts at `1.55.27.dev1`.

## Deployments

[Bioplatforms Australia - Australian Microbiome Search Facility](https://data.bioplatforms.com/bpa/otu/)

## Licence

Copyright &copy; 2017, Bioplatforms Australia.

BPA OTU is released under the GNU Affero GPL. See source for a licence copy.

## Contributing

- Fork relevant branch (`master` or applicable feature branch)
- Make changes on a new feature branch
- Submit pull request
