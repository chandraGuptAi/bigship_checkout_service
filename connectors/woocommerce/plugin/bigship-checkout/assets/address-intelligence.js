/**
 * BigShip Address Intelligence: advisory address feedback on Classic Checkout and Checkout Blocks.
 *
 * - Talks only to this store's REST routes (bigship-checkout/v1/ai/*); no BigShip credential ever reaches the page.
 * - Debounced: one request after the customer pauses typing. Every response carries a sequence number and an older
 *   response is ignored when a newer request was made (stale-response protection); the previous request is aborted.
 * - Never changes a field on its own. A suggestion is applied only when the customer clicks it, and the customer can
 *   keep the address exactly as typed. It never blocks "Place order".
 * - All text is set with textContent (no innerHTML). Any failure hides the panel (fail-open).
 */
( function () {
	'use strict';

	var cfg = window.BigShipAI;
	var root = document.getElementById( 'bigship-ai' );
	if ( ! cfg || ! root || ! window.fetch ) {
		return;
	}
	var t = cfg.i18n;
	var FIELDS = [ 'first_name', 'last_name', 'company', 'address_1', 'address_2', 'city', 'state', 'postcode', 'country' ];
	var seq = 0;
	var timer = null;
	var controller = null;
	var lastKey = '';
	var offered = 0;
	var applied = 0;
	var decided = false;

	// --------------------------------------------------------------------------------------------- helpers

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

	function post( path, body, signal ) {
		return window.fetch( cfg.rest + path, {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json', 'X-BigShip-AI-Token': cfg.token },
			body: JSON.stringify( body ),
			signal: signal,
		} ).then( function ( r ) {
			return r.json().catch( function () { return { ok: false }; } ).then( function ( d ) {
				d.httpStatus = r.status;
				return d;
			} );
		} );
	}

	function hide() {
		root.hidden = true;
		root.textContent = '';
	}

	function show( children, kind ) {
		root.textContent = '';
		root.className = 'bigship-ai bigship-ai--' + ( kind || 'info' );
		root.appendChild( el( 'p', { class: 'bigship-ai__title', text: t.title } ) );
		children.forEach( function ( c ) { if ( c ) { root.appendChild( c ); } } );
		root.hidden = false;
	}

	// -------------------------------------------------------------------------------- reading the address

	function classicGroup() {
		var ship = document.getElementById( 'ship-to-different-address-checkbox' );
		return ship && ship.checked ? 'shipping' : 'billing';
	}

	function readClassic() {
		var g = classicGroup();
		var out = { _group: g };
		FIELDS.forEach( function ( k ) {
			var f = document.getElementById( g + '_' + k );
			out[ k ] = f ? String( f.value || '' ) : '';
		} );
		if ( ! out.country ) {
			out.country = 'IN';
		}
		return out;
	}

	function blocksStore() {
		return window.wp && window.wp.data ? window.wp.data : null;
	}

	function readBlocks() {
		var data = blocksStore();
		if ( ! data ) {
			return null;
		}
		var cart = data.select( 'wc/store/cart' );
		var c = cart && typeof cart.getCustomerData === 'function' ? cart.getCustomerData() : null;
		if ( ! c ) {
			return null;
		}
		var a = c.shippingAddress && c.shippingAddress.address_1 ? c.shippingAddress : c.billingAddress;
		var out = { _group: a === c.shippingAddress ? 'shipping' : 'billing' };
		FIELDS.forEach( function ( k ) { out[ k ] = a && a[ k ] ? String( a[ k ] ) : ''; } );
		return out;
	}

	function read() {
		return cfg.mode === 'blocks' ? readBlocks() : readClassic();
	}

	function keyOf( a ) {
		return a ? FIELDS.map( function ( k ) { return ( a[ k ] || '' ).trim().toLowerCase(); } ).join( '|' ) : '';
	}

	// ------------------------------------------------------------------------------- applying a suggestion

	function applyClassic( group, field, value ) {
		var f = document.getElementById( group + '_' + field );
		if ( ! f ) {
			return false;
		}
		if ( window.jQuery ) {
			window.jQuery( f ).val( value ).trigger( 'change' );
		} else {
			f.value = value;
			f.dispatchEvent( new Event( 'change', { bubbles: true } ) );
		}
		return true;
	}

	function applyBlocks( group, field, value ) {
		var data = blocksStore();
		var store = data && data.dispatch( 'wc/store/cart' );
		var cart = data && data.select( 'wc/store/cart' );
		if ( ! store || ! cart ) {
			return false;
		}
		var c = cart.getCustomerData();
		var patch = {};
		patch[ field ] = value;
		if ( group === 'shipping' && typeof store.setShippingAddress === 'function' ) {
			store.setShippingAddress( Object.assign( {}, c.shippingAddress, patch ) );
		}
		if ( ( group === 'billing' || ( c.billingAddress && c.billingAddress.address_1 === c.shippingAddress.address_1 ) ) && typeof store.setBillingAddress === 'function' ) {
			store.setBillingAddress( Object.assign( {}, c.billingAddress, patch ) );
		}
		return true;
	}

	function apply( group, s ) {
		var value = s.value !== undefined ? s.value : s.suggested;
		return cfg.mode === 'blocks' ? applyBlocks( group, s.field, value ) : applyClassic( group, s.field, value );
	}

	function report( outcome ) {
		if ( decided || ! offered ) {
			return Promise.resolve();
		}
		decided = true;
		return post( 'outcome', { outcome: outcome } ).catch( function () {} );
	}

	/** Before a newer assessment replaces the offered suggestions, record what the customer did with them. */
	function flushOutcome() {
		if ( ! offered || decided ) {
			return Promise.resolve();
		}
		return report( applied === 0 ? 'dismissed' : ( applied === offered ? 'accepted' : 'partially_accepted' ) );
	}

	// -------------------------------------------------------------------------------------------- rendering

	function render( res, group ) {
		if ( ! res || ! res.ok || res.fallback ) {
			hide();
			return;
		}
		if ( res.status === 'waiting' || res.status === 'not_applicable' ) {
			hide();
			return;
		}
		var head = {
			HIGH_QUALITY: [ t.good, 'good' ],
			NEEDS_ATTENTION: [ t.attention, 'attention' ],
			INCOMPLETE: [ t.incomplete, 'attention' ],
			UNABLE_TO_ASSESS: [ t.unable, 'info' ],
		}[ res.status ] || [ t.unable, 'info' ];
		var parts = [ el( 'p', { class: 'bigship-ai__status', id: 'bigship-ai-status', 'data-status': res.status, text: head[ 0 ] } ) ];
		if ( res.reasons && res.reasons.length && res.status !== 'HIGH_QUALITY' ) {
			parts.push( el( 'ul', { class: 'bigship-ai__reasons', id: 'bigship-ai-reasons' }, res.reasons.map( function ( r ) {
				return el( 'li', { 'data-code': r.code, text: r.message } );
			} ) ) );
		}
		var sugg = res.suggestions || [];
		offered = sugg.length;
		applied = 0;
		decided = false;
		if ( sugg.length ) {
			var list = el( 'ul', { class: 'bigship-ai__suggestions', id: 'bigship-ai-suggestions' }, sugg.map( function ( s ) {
				var label = ( t.fields[ s.label_field ] || s.label_field ) + ': ' + s.suggested;
				var btn = el( 'button', { type: 'button', class: 'button bigship-ai__use', 'data-field': s.field, text: t.use } );
				btn.addEventListener( 'click', function () {
					if ( apply( group, s ) ) {
						btn.disabled = true;
						applied += 1;
						if ( applied === offered ) {
							report( 'accepted' );
						}
						note.textContent = t.applied;
					}
				} );
				return el( 'li', {}, [ el( 'span', { class: 'bigship-ai__sugg-text', text: label } ), btn,
					el( 'span', { class: 'bigship-ai__sugg-reason', text: s.reason } ) ] );
			} ) );
			var all = el( 'button', { type: 'button', class: 'button bigship-ai__apply-all', id: 'bigship-ai-apply', text: t.useAll } );
			var keep = el( 'button', { type: 'button', class: 'bigship-ai__keep', id: 'bigship-ai-keep', text: t.keep } );
			var note = el( 'p', { class: 'bigship-ai__note', role: 'status' } );
			all.addEventListener( 'click', function () {
				sugg.forEach( function ( s ) { apply( group, s ); } );
				applied = offered;
				report( 'accepted' );
				note.textContent = t.applied;
			} );
			keep.addEventListener( 'click', function () {
				report( applied ? 'partially_accepted' : 'dismissed' );
				note.textContent = t.kept;
			} );
			parts.push( el( 'p', { class: 'bigship-ai__suggest-title', text: t.suggest } ), list,
				el( 'div', { class: 'bigship-ai__actions' }, [ all, keep ] ), note );
		}
		parts.push( el( 'p', { class: 'bigship-ai__optional', text: t.optional } ) );
		show( parts, head[ 1 ] );
	}

	// ----------------------------------------------------------------------------------------------- flow

	function assess() {
		var a = read();
		var key = keyOf( a );
		if ( ! a || key === lastKey ) {
			return;
		}
		lastKey = key;
		if ( ( a.country || 'IN' ).toUpperCase() !== 'IN' || ! a.address_1 || ! /^\s*\d[\d\s]{4,7}\s*$/.test( a.postcode || '' ) ) {
			hide();
			return;
		}
		var mine = ++seq;
		if ( controller && controller.abort ) {
			controller.abort();
		}
		controller = window.AbortController ? new window.AbortController() : null;
		show( [ el( 'p', { class: 'bigship-ai__status', text: t.checking } ) ], 'info' );
		var group = a._group;
		delete a._group;
		var signal = controller ? controller.signal : undefined;
		flushOutcome().then( function () {
			if ( mine !== seq ) {
				return undefined; // a newer request superseded this one
			}
			return post( 'assess', { address: a }, signal ).then( function ( res ) {
				if ( mine !== seq ) {
					return;
				}
				render( res, group );
			} );
		} ).catch( function ( err ) {
			if ( mine === seq && ! ( err && err.name === 'AbortError' ) ) {
				hide();
			}
		} );
	}

	function schedule() {
		window.clearTimeout( timer );
		timer = window.setTimeout( assess, cfg.debounce || 900 );
	}

	if ( cfg.mode === 'blocks' ) {
		var data = blocksStore();
		if ( ! data || typeof data.subscribe !== 'function' ) {
			return;
		}
		var prev = '';
		data.subscribe( function () {
			var k = keyOf( readBlocks() );
			if ( k !== prev ) {
				prev = k;
				schedule();
			}
		} );
		schedule();
	} else {
		var selector = [ 'billing', 'shipping' ].map( function ( g ) {
			return [ 'address_1', 'address_2', 'city', 'state', 'postcode', 'country' ].map( function ( k ) { return '#' + g + '_' + k; } ).join( ',' );
		} ).join( ',' ) + ',#ship-to-different-address-checkbox';
		document.addEventListener( 'input', function ( e ) { if ( e.target && e.target.matches && e.target.matches( selector ) ) { schedule(); } } );
		document.addEventListener( 'change', function ( e ) { if ( e.target && e.target.matches && e.target.matches( selector ) ) { schedule(); } } );
		if ( window.jQuery ) {
			window.jQuery( document.body ).on( 'change', selector, schedule ); // select2 state field
		}
		schedule();
	}
}() );
