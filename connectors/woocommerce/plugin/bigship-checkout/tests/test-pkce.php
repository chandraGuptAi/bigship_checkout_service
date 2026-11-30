<?php
/**
 * Dependency-free CLI checks (excluded from the release ZIP): php tests/test-pkce.php
 * Verifies the PKCE S256 implementation against the RFC 7636 Appendix B vector.
 */
define( 'ABSPATH', __DIR__ . '/' );
function untrailingslashit( $s ) { return rtrim( $s, '/' ); }
require __DIR__ . '/../includes/authentication/class-connect.php';
$verifier  = 'dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk';
$expected  = 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM';
$actual    = BigShip_Checkout_Connect::pkce_challenge( $verifier );
if ( $actual !== $expected ) {
	fwrite( STDERR, "FAIL pkce: $actual\n" );
	exit( 1 );
}
echo "OK pkce_challenge matches RFC 7636 vector\n";
