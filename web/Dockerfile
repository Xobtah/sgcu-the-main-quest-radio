FROM nginx:1.27-alpine

# Drop-in static site. The default nginx config serves /usr/share/nginx/html
# on port 80, which is exactly what we want.
COPY radio-cassette.png /usr/share/nginx/html/radio-cassette.png
COPY index.html /usr/share/nginx/html/index.html

# Add a small custom config so we get sensible cache headers and gzip.
RUN printf '%s\n' \
  'server {' \
  '  listen 80;' \
  '  server_name _;' \
  '  root /usr/share/nginx/html;' \
  '  index index.html;' \
  '  gzip on;' \
  '  gzip_types text/plain text/css application/javascript application/json image/svg+xml;' \
  '  location = /index.html {' \
  '    add_header Cache-Control "no-cache, must-revalidate";' \
  '  }' \
  '  location / {' \
  '    try_files $uri $uri/ /index.html;' \
  '  }' \
  '}' > /etc/nginx/conf.d/default.conf

EXPOSE 80
