#!/usr/bin/env bash
# Reproducible local WordPress + WooCommerce for connector integration tests.
#   bash scripts/wp_local_setup.sh          (idempotent; requires Docker and internet access for wordpress.org)
# Credentials are generated into connectors/woocommerce/local/.env (git-ignored).
set -euo pipefail
cd "$(dirname "$0")/../connectors/woocommerce/local"
if [ ! -f .env ]; then
  printf 'WP_DB_PASSWORD=%s\nWP_ADMIN_PASSWORD=%s\nWP_MANAGER_PASSWORD=%s\nWP_SUBSCRIBER_PASSWORD=%s\n' \
    "$(openssl rand -hex 16)" "$(openssl rand -hex 12)" "$(openssl rand -hex 12)" "$(openssl rand -hex 12)" > .env
fi
set -a; . ./.env; set +a
docker compose up -d db wordpress
for i in $(seq 1 60); do curl -s -o /dev/null http://localhost:18180/wp-admin/install.php && break; sleep 2; done
wp() { MSYS_NO_PATHCONV=1 docker compose run --rm -T wpcli wp "$@"; }
if ! wp core is-installed >/dev/null 2>&1; then
  wp core install --url=http://localhost:18180 --title="BigShip Local Store" --admin_user=admin \
    --admin_password="$WP_ADMIN_PASSWORD" --admin_email=admin@example.test --skip-email
fi
wp plugin is-installed woocommerce || wp plugin install woocommerce
wp plugin activate woocommerce
wp rewrite structure '/%postname%/' --hard
wp option update woocommerce_currency INR
wp option update woocommerce_default_country "IN:MH"
wp option update woocommerce_coming_soon no
wp option update woocommerce_store_address "1 Test Street"
wp option update woocommerce_store_city "Mumbai"
wp option update woocommerce_store_postcode "400001"
wp option update woocommerce_cod_settings '{"enabled":"yes","title":"Cash on delivery","description":"Pay with cash upon delivery.","instructions":"","enable_for_methods":[],"enable_for_virtual":"yes"}' --format=json
wp wc tool run install_pages --user=admin >/dev/null
if [ -z "$(wp wc product list --user=admin --sku=BSC-TEST-1 --field=id)" ]; then
  wp wc product create --user=admin --name="Test Product" --sku=BSC-TEST-1 --regular_price=499 --type=simple --status=publish >/dev/null
fi
wp user get manager >/dev/null 2>&1 || wp user create manager manager@example.test --role=shop_manager --user_pass="$WP_MANAGER_PASSWORD"
wp user get subscriber1 >/dev/null 2>&1 || wp user create subscriber1 subscriber@example.test --role=subscriber --user_pass="$WP_SUBSCRIBER_PASSWORD"
echo "WordPress $(wp core version) / WooCommerce $(wp plugin get woocommerce --field=version) ready at http://localhost:18180 (admin password in connectors/woocommerce/local/.env)"
