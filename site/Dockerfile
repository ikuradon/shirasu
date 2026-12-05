# shirasu.yabu.me: the static site, served by unprivileged nginx (UID 101, port 8080).
# Run python3 site/build.py first: it copies licenses/README.md to data/licenses.md
# and assets/brand/icon-512.png, icon-1024.png to data/ (served at /icon-512.png, /icon-1024.png),
# with the header logo and the favicons from assets/brand (served under their own names).
#   python3 site/build.py && docker build -t shirasu-site site
# Runs read-only; nginx writes only its pid and temp files to /tmp (mount a tmpfs).
FROM nginxinc/nginx-unprivileged:1.30-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY index.html app.js style.css theme-init.js /srv/site/
COPY js/ /srv/site/js/
COPY vendor/ /srv/site/vendor/
COPY map/ /srv/site/map/
COPY data/licenses.md /srv/site/data/licenses.md
COPY data/icon-512.png data/icon-1024.png /srv/site/
COPY data/logo-small.svg data/favicon.svg data/favicon.ico data/favicon-32.png data/favicon-16.png \
     data/apple-touch-icon.png /srv/site/
