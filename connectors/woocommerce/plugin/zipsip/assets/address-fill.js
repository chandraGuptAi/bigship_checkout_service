/**
 * Zipsip Address Fill: checkout widget for Classic Checkout and Checkout Blocks.
 *
 * - Talks only to this store's own REST routes (zipsip/v1/af/*). It never sees a Zipsip credential or the
 *   customer session token; those stay server-side in HttpOnly cookies.
 * - All dynamic text is set with textContent (no innerHTML), so shopper or server data can never inject markup.
 * - Any failure hides the widget and leaves the normal WooCommerce form untouched (fail-open).
 */
( function () {
	'use strict';

	var cfg = window.ZipSipAF;
	var root = document.getElementById( 'zipsip-af' );
	if ( ! cfg || ! root ) {
		return;
	}
	var t = cfg.i18n;
	var typedPhone = '';

	// ----------------------------------------------------------------------------------------------- helpers

	function el( tag, attrs, children ) {
		var node = document.createElement( tag );
		Object.keys( attrs || {} ).forEach( function ( k ) {
			if ( k === 'text' ) {
				node.textContent = attrs[ k ];
			} else if ( k === 'on' ) {
				Object.keys( attrs.on ).forEach( function ( ev ) { node.addEventListener( ev, attrs.on[ ev ] ); } );
			} else {
				node.setAttribute( k, attrs[ k ] );
			}
		} );
		( children || [] ).forEach( function ( c ) { if ( c ) { node.appendChild( c ); } } );
		return node;
	}

	function api( method, path, body ) {
		return window.fetch( cfg.rest + path, {
			method: method,
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json', 'X-ZipSip-AF-Token': cfg.token },
			body: body ? JSON.stringify( body ) : undefined,
		} ).then( function ( r ) {
			return r.json().catch( function () { return {}; } ).then( function ( data ) {
				data.status = r.status;
				return data;
			} );
		}, function () {
			return { ok: false, status: 0, code: 'unavailable', fallback: true };
		} );
	}

	function render( children ) {
		root.textContent = '';
		root.appendChild( el( 'p', { class: 'zipsip-af__title', text: t.title } ) );
		children.forEach( function ( c ) { if ( c ) { root.appendChild( c ); } } );
		root.hidden = false;
	}

	function message( text, kind ) {
		return el( 'p', { class: 'zipsip-af__msg zipsip-af__msg--' + ( kind || 'info' ), role: kind === 'error' ? 'alert' : 'status', text: text } );
	}

	/** Fail-open: say so briefly, then get out of the way. The checkout form is untouched. */
	function giveUp() {
		render( [ message( t.unavailable, 'info' ) ] );
		setTimeout( function () { root.hidden = true; }, 6000 );
	}

	function handleError( res, fallbackText ) {
		if ( res.fallback || res.status === 0 || res.status >= 500 || res.status === 403 ) {
			giveUp();
			return true;
		}
		if ( res.code === 'session_expired' ) {
			cfg.hasSession = false;
			showPhone();
			return true;
		}
		return fallbackText || null;
	}

	// ------------------------------------------------------------------------------------- field autofill

	var CLASSIC = [ 'first_name', 'last_name', 'company', 'address_1', 'address_2', 'city', 'postcode', 'phone' ];

	function setClassic( id, value ) {
		var field = document.getElementById( id );
		if ( ! field ) {
			return;
		}
		if ( window.jQuery ) {
			window.jQuery( field ).val( value ).trigger( 'change' );
		} else {
			field.value = value;
			field.dispatchEvent( new Event( 'change', { bubbles: true } ) );
		}
	}

	function fillClassic( a ) {
		[ 'billing', 'shipping' ].forEach( function ( group ) {
			if ( ! document.getElementById( group + '_first_name' ) ) {
				return;
			}
			setClassic( group + '_country', 'IN' ); // country first: it reloads the state list
			CLASSIC.forEach( function ( k ) {
				if ( k !== 'phone' || group === 'billing' ) {
					setClassic( group + '_' + k, a[ k ] || '' );
				}
			} );
			setClassic( group + '_state', a.state );
		} );
		if ( window.jQuery ) {
			window.jQuery( document.body ).trigger( 'update_checkout' );
		}
	}

	function fillBlocks( a ) {
		var store = window.wp && window.wp.data && window.wp.data.dispatch( 'wc/store/cart' );
		if ( ! store || typeof store.setBillingAddress !== 'function' ) {
			return false;
		}
		var address = {
			first_name: a.first_name, last_name: a.last_name, company: a.company, address_1: a.address_1, address_2: a.address_2,
			city: a.city, state: a.state, postcode: a.postcode, country: 'IN', phone: a.phone,
		};
		store.setBillingAddress( address );
		if ( typeof store.setShippingAddress === 'function' ) {
			store.setShippingAddress( address );
		}
		return true;
	}

	function fill( address ) {
		var a = Object.assign( {}, address );
		if ( ! a.phone && typedPhone ) {
			a.phone = typedPhone;
		}
		if ( cfg.mode === 'blocks' ) {
			return fillBlocks( a );
		}
		fillClassic( a );
		return true;
	}

	// ------------------------------------------------------------------------------------------------ steps

	function sendOtp() {
		api( 'POST', 'otp/send', { phone: typedPhone } ).then( function ( res ) {
			if ( res.ok ) {
				showCode( res.resend_after_s || 30 );
			} else if ( res.code === 'rate_limited' ) {
				showPhone( t.wait );
			} else if ( res.code === 'invalid_input' ) {
				showPhone( t.invalidPhone );
			} else {
				handleError( res );
			}
		} );
	}

	/**
	 * Phone step. With a trusted session on this device the shopper is asked for the number only: if it is the
	 * number this device verified, the saved address fills without OTP. Any other number goes through OTP.
	 */
	function showPhone( errorText ) {
		var recognise = !! ( cfg.hasSession && cfg.retrieval );
		var input = el( 'input', { type: 'tel', id: 'zipsip-af-phone', inputmode: 'tel', autocomplete: 'tel', maxlength: '16', 'aria-label': t.phone, placeholder: t.phone } );
		if ( typedPhone ) {
			input.value = typedPhone;
		}
		var button = el( 'button', { type: 'button', class: 'button zipsip-af__btn', id: 'zipsip-af-send', text: recognise ? t['continue'] : t.send } );
		function submit() {
			typedPhone = input.value.replace( /\D/g, '' ).slice( -10 );
			if ( ! /^[6-9]\d{9}$/.test( typedPhone ) ) {
				showPhone( t.invalidPhone );
				return;
			}
			button.disabled = true;
			if ( ! recognise ) {
				sendOtp();
				return;
			}
			api( 'POST', 'recognize', { phone: typedPhone } ).then( function ( res ) {
				if ( res.ok && res.match ) {
					loadAddresses( true );
				} else if ( res.ok || res.code === 'invalid_input' ) {
					cfg.hasSession = false; // a different number: this device's session is not theirs
					res.ok ? sendOtp() : showPhone( t.invalidPhone );
				} else {
					handleError( res );
				}
			} );
		}
		button.addEventListener( 'click', submit );
		input.addEventListener( 'keydown', function ( e ) {
			if ( e.key === 'Enter' ) {
				e.preventDefault(); // Enter must not submit the checkout form
				submit();
			}
		} );
		render( [ recognise ? message( t.welcomeBack ) : null, el( 'div', { class: 'zipsip-af__row' }, [ input, button ] ), errorText ? message( errorText, 'error' ) : null ] );
	}

	function showCode( resendAfter, errorText ) {
		var input = el( 'input', { type: 'text', id: 'zipsip-af-code', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: '8', 'aria-label': t.code, placeholder: t.code } );
		var verify = el( 'button', { type: 'button', class: 'button zipsip-af__btn', id: 'zipsip-af-verify', text: t.verify } );
		var resend = el( 'button', { type: 'button', class: 'zipsip-af__link', id: 'zipsip-af-resend', text: t.resend } );
		var change = el( 'button', { type: 'button', class: 'zipsip-af__link', text: t.change, on: { click: function () { showPhone(); } } } );
		resend.disabled = true;
		setTimeout( function () { resend.disabled = false; }, resendAfter * 1000 );
		resend.addEventListener( 'click', function () {
			api( 'POST', 'otp/send', { phone: typedPhone } ).then( function ( res ) {
				if ( res.ok ) {
					showCode( res.resend_after_s || 30 );
				} else if ( res.code === 'rate_limited' ) {
					showCode( res.retry_after || 30, t.wait );
				} else if ( res.code === 'invalid_input' ) {
					showPhone( t.invalidPhone );
				} else {
					handleError( res );
				}
			} );
		} );
		verify.addEventListener( 'click', function () {
			verify.disabled = true;
			api( 'POST', 'otp/verify', { code: input.value } ).then( function ( res ) {
				if ( res.ok ) {
					cfg.hasSession = true;
					loadAddresses( true );
				} else if ( res.code === 'invalid_code' ) {
					showCode( 0, t.invalidCode );
				} else {
					handleError( res );
				}
			} );
		} );
		render( [ message( t.sent ), el( 'div', { class: 'zipsip-af__row' }, [ input, verify ] ), el( 'div', { class: 'zipsip-af__row' }, [ resend, change ] ),
			errorText ? message( errorText, 'error' ) : null ] );
	}

	function saveBox() {
		var box = el( 'input', { type: 'checkbox', id: 'zipsip-af-save' } );
		box.checked = true; // saving is part of the merchant's plan and on by default (the server starts with save on); unticking opts out
		box.addEventListener( 'change', function () {
			api( 'POST', 'save', { save: box.checked } ).then( function ( res ) {
				if ( ! res.ok ) {
					box.checked = false;
					handleError( res );
				}
			} );
		} );
		return el( 'div', { class: 'zipsip-af__consent' }, [
			el( 'label', { for: 'zipsip-af-save' }, [ box, document.createTextNode( ' ' + t.save ) ] ),
			el( 'p', { class: 'zipsip-af__notice', text: t.notice } ),
		] );
	}

	function footer( hasConsent ) {
		var signout = el( 'button', { type: 'button', class: 'zipsip-af__link', id: 'zipsip-af-signout', text: t.signout } );
		signout.addEventListener( 'click', function () {
			api( 'POST', 'logout' ).then( function () {
				cfg.hasSession = false;
				typedPhone = '';
				showPhone();
			} );
		} );
		var parts = [ signout ];
		if ( hasConsent ) {
			var forget = el( 'button', { type: 'button', class: 'zipsip-af__link', id: 'zipsip-af-forget', text: t.forget } );
			forget.addEventListener( 'click', function () {
				api( 'POST', 'forget' ).then( function ( res ) {
					if ( res.ok ) {
						render( [ message( t.forgotten ), saveBox(), footer( false ) ] );
					} else {
						handleError( res );
					}
				} );
			} );
			parts.push( forget );
		}
		return el( 'div', { class: 'zipsip-af__row zipsip-af__footer' }, parts );
	}

	function addressOption( item, checked ) {
		var radio = el( 'input', { type: 'radio', name: 'zipsip-af-address', value: item.id, id: 'zipsip-af-a-' + item.id } );
		radio.checked = checked;
		var summary = [ item.label, item.name, item.line1, item.city + ' ' + item.postcode ].filter( Boolean ).join( ' · ' );
		return el( 'label', { class: 'zipsip-af__address', for: 'zipsip-af-a-' + item.id }, [
			radio, el( 'span', { text: ' ' + summary } ), item.is_default ? el( 'em', { class: 'zipsip-af__default', text: ' ' + t.default } ) : null,
		] );
	}

	/** Fill the form with one saved address. */
	function applyAddress( id, res, button ) {
		if ( button ) {
			button.disabled = true;
		}
		api( 'POST', 'addresses/' + encodeURIComponent( id ) + '/select' ).then( function ( r ) {
			if ( r.ok && fill( r.address ) ) {
				var other = res.items.length > 1 ? el( 'button', { type: 'button', class: 'zipsip-af__link', id: 'zipsip-af-other', text: t.other, on: { click: function () { loadAddresses( false ); } } } ) : null;
				render( [ message( t.filled, 'success' ), other ? el( 'div', { class: 'zipsip-af__row' }, [ other ] ) : null, saveBox(), footer( res.has_consent ) ] );
			} else {
				handleError( r ) || giveUp();
			}
		} );
	}

	/** autoFill: fill the default (else most recent) saved address straight away instead of waiting for a click. */
	function loadAddresses( autoFill ) {
		api( 'GET', 'addresses' ).then( function ( res ) {
			if ( ! res.ok ) {
				if ( res.code === 'session_expired' ) {
					cfg.hasSession = false;
					showPhone();
				} else {
					handleError( res );
				}
				return;
			}
			if ( ! res.items.length ) {
				render( [ message( t.none ), saveBox(), footer( res.has_consent ) ] );
				return;
			}
			if ( autoFill ) {
				var pick = res.items.filter( function ( it ) { return it.is_default; } )[ 0 ] || res.items[ 0 ];
				applyAddress( pick.id, res );
				return;
			}
			var list = el( 'div', { class: 'zipsip-af__list', role: 'radiogroup', 'aria-label': t.saved }, res.items.map( function ( it, i ) { return addressOption( it, i === 0 ); } ) );
			var use = el( 'button', { type: 'button', class: 'button zipsip-af__btn', id: 'zipsip-af-use', text: t.use } );
			var manual = el( 'button', { type: 'button', class: 'zipsip-af__link', id: 'zipsip-af-manual', text: t.manual } );
			use.addEventListener( 'click', function () {
				var chosen = root.querySelector( 'input[name="zipsip-af-address"]:checked' );
				if ( chosen ) {
					applyAddress( chosen.value, res, use );
				}
			} );
			manual.addEventListener( 'click', function () {
				render( [ saveBox(), footer( res.has_consent ) ] );
			} );
			render( [ el( 'p', { class: 'zipsip-af__subtitle', text: t.saved } ), list, el( 'div', { class: 'zipsip-af__row' }, [ use, manual ] ), footer( res.has_consent ) ] );
		} );
	}

	// Same device with a trusted session: number only (no OTP if it matches). Otherwise: number, then OTP.
	showPhone();
}() );
