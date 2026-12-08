/**
 * Zipsip Checkout (customer-facing). Vanilla JS, no build step.
 *
 * Source of truth is WooCommerce: every cart, shipping, coupon, tax and total figure comes from the Store API
 * response, and the order is created by POST /wc/store/v1/checkout, which recalculates everything server-side and
 * runs the merchant's payment gateway. This script only renders that state and sends the customer's input.
 *
 * Address Fill (OTP + saved addresses) and Address Risk use the plugin's own REST routes (zipsip/v1/af, /ai), which
 * call Zipsip server-to-server. If they fail, the checkout continues without them.
 */
(function () {
	'use strict';
	var C = window.ZipSipCheckout;
	var root = document.getElementById('zipsip-checkout');
	if (!C || !root) {
		return;
	}
	var T = C.i18n;
	var AF = C.features && C.features.address_fill;
	var AI = C.features && C.features.address_risk;
	var nonce = C.nonce;

	// Fallback link if booting takes too long (slow network, script conflict).
	var bootTimer = setTimeout(function () {
		var f = root.querySelector('.zsc-boot-fallback');
		if (f) { f.hidden = false; }
	}, 8000);

	// ------------------------------------------------------------------------------------------ utilities

	function esc(s) {
		return String(s === undefined || s === null ? '' : s).replace(/[&<>"']/g, function (c) {
			return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
		});
	}
	/** Store API strings may carry HTML entities or markup: reduce to plain text (parsing never runs scripts). */
	function plain(s) {
		if (!s) { return ''; }
		var d = new DOMParser().parseFromString(String(s), 'text/html');
		return (d.body.textContent || '').trim();
	}
	function $(sel, el) { return (el || root).querySelector(sel); }
	function $all(sel, el) { return Array.prototype.slice.call((el || root).querySelectorAll(sel)); }
	function debounce(fn, ms) {
		var t;
		return function () { var a = arguments; clearTimeout(t); t = setTimeout(function () { fn.apply(null, a); }, ms); };
	}

	function money(minor, totals) {
		var t = totals || (state.cart && state.cart.totals) || {};
		var unit = typeof t.currency_minor_unit === 'number' ? t.currency_minor_unit : 2;
		var n = parseInt(minor || 0, 10) / Math.pow(10, unit);
		var fixed = n.toFixed(unit).split('.');
		var ts = t.currency_thousand_separator === undefined ? ',' : t.currency_thousand_separator;
		var ds = t.currency_decimal_separator || '.';
		var intPart = fixed[0].replace(/\B(?=(\d{3})+(?!\d))/g, ts);
		var body = intPart + (unit > 0 ? ds + fixed[1] : '');
		return plain(t.currency_prefix || '') + body + plain(t.currency_suffix || '');
	}

	// ------------------------------------------------------------------------------------------ Store API

	function api(method, path, body) {
		var headers = { 'Content-Type': 'application/json', 'Accept': 'application/json' };
		if (method !== 'GET') { headers.Nonce = nonce; }
		return fetch(C.storeApi + path, {
			method: method,
			headers: headers,
			credentials: 'same-origin',
			body: body ? JSON.stringify(body) : undefined
		}).then(function (r) {
			var n = r.headers.get('Nonce');
			if (n) { nonce = n; }
			return r.json().catch(function () { return {}; }).then(function (data) {
				return { ok: r.ok, status: r.status, data: data };
			});
		});
	}

	/** Zipsip plugin route (Address Fill / Address Risk) with its checkout-bound CSRF token. */
	function zs(feature, method, path, body) {
		var cfg = feature === 'af' ? AF : AI;
		var h = { 'Content-Type': 'application/json', 'Accept': 'application/json' };
		h[feature === 'af' ? 'X-ZipSip-AF-Token' : 'X-ZipSip-AI-Token'] = cfg.token;
		return fetch(cfg.rest + path, { method: method, headers: h, credentials: 'same-origin', body: body ? JSON.stringify(body) : undefined })
			.then(function (r) { return r.json().catch(function () { return {}; }).then(function (d) { return { status: r.status, data: d }; }); })
			.catch(function () { return { status: 0, data: { ok: false, fallback: true } }; });
	}

	function errorMessage(res) {
		var d = res && res.data;
		if (d && d.message) { return plain(d.message); }
		return T.genericError;
	}

	// ------------------------------------------------------------------------------------------ state

	var state = {
		cart: null,
		busy: false,          // a cart mutation is in flight
		placing: false,       // checkout POST in flight (no double submit)
		payment: '',
		errors: {},
		summaryOpen: false,
		lastAddressKey: '',
		af: { step: 'idle', phone: '', items: [], verified: false, resendAt: 0, message: '' },
		ai: { status: '', suggestions: [], reasons: [], key: '', dismissed: false }
	};

	function setCart(cart) {
		if (!cart || !cart.items || state.placing) { return; } // while placing, only the checkout response counts
		var before = state.cart;
		state.cart = cart;
		if (!cart.items.length) {
			// Last item removed: WooCommerce shows its own empty-cart page.
			window.location.href = C.urls.cart;
			return;
		}
		renderSummary();
		renderShipping();
		renderPayments();
		renderPlaceButton();
		if (before && cart.errors && cart.errors.length) {
			notice(cart.errors.map(function (e) { return plain(e.message); }).join(' '), 'error');
		}
	}

	function mutate(path, body) {
		state.busy = true;
		root.classList.add('zsc-busy');
		var p = api('POST', path, body).then(function (res) {
			state.busy = false;
			root.classList.remove('zsc-busy');
			if (res.ok) {
				setCart(res.data);
			} else if (res.data && res.data.data && res.data.data.cart) {
				setCart(res.data.data.cart);
			}
			return res;
		}).catch(function () {
			state.busy = false;
			root.classList.remove('zsc-busy');
			return { ok: false, status: 0, data: {} };
		});
		state.inflight = p;
		return p;
	}

	// ------------------------------------------------------------------------------------------ layout

	function field(id, label, opts) {
		opts = opts || {};
		var attrs = ' id="zsc-' + id + '" name="' + id + '"' + (opts.autocomplete ? ' autocomplete="' + opts.autocomplete + '"' : '') +
			(opts.inputmode ? ' inputmode="' + opts.inputmode + '"' : '') + (opts.maxlength ? ' maxlength="' + opts.maxlength + '"' : '') +
			(opts.required ? ' aria-required="true"' : '') + ' aria-describedby="zsc-' + id + '-err"';
		var control = opts.select
			? '<select' + attrs + '></select>'
			: (opts.textarea ? '<textarea rows="2"' + attrs + '></textarea>' : '<input type="' + (opts.type || 'text') + '"' + attrs + ' placeholder=" ">');
		return '<div class="zsc-field' + (opts.half ? ' zsc-half' : '') + (opts.cls ? ' ' + opts.cls : '') + '" data-field="' + id + '">' +
			(opts.prefix ? '<div class="zsc-prefixed"><span class="zsc-prefix" id="zsc-' + id + '-prefix">' + esc(opts.prefix) + '</span>' + control + '</div>' : control) +
			'<label for="zsc-' + id + '">' + esc(label) + '</label>' +
			'<p class="zsc-err" id="zsc-' + id + '-err" role="alert"></p></div>';
	}

	function addressFields(prefix) {
		var pin = T.pincode;
		return '<div class="zsc-row">' +
			field(prefix + 'country', T.country, { select: true, autocomplete: (prefix === 'b_' ? 'billing' : 'shipping') + ' country', required: true }) +
			field(prefix + 'postcode', pin, { half: true, inputmode: 'numeric', maxlength: 10, autocomplete: (prefix === 'b_' ? 'billing' : 'shipping') + ' postal-code', required: true }) +
			'</div>' +
			field(prefix + 'house', T.house, { autocomplete: (prefix === 'b_' ? 'billing' : 'shipping') + ' address-line1', maxlength: 120, required: true }) +
			field(prefix + 'street', T.street, { autocomplete: (prefix === 'b_' ? 'billing' : 'shipping') + ' address-line2', maxlength: 120, required: true }) +
			field(prefix + 'landmark', T.landmark, { maxlength: 80 }) +
			'<div class="zsc-row">' +
			field(prefix + 'city', T.city, { half: true, autocomplete: (prefix === 'b_' ? 'billing' : 'shipping') + ' address-level2', maxlength: 80, required: true }) +
			field(prefix + 'state', T.state, { half: true, select: true, autocomplete: (prefix === 'b_' ? 'billing' : 'shipping') + ' address-level1', required: true }) +
			'</div>';
	}

	function layout() {
		var logo = esc(T.storeAt) + ' ' + (C.logo ? '<img class="zsc-logo" src="' + esc(C.logo) + '" alt="' + esc(C.store) + '">' : '<b class="zsc-store">' + esc(C.store) + '</b>');
		var login = !C.loggedIn ? '<p class="zsc-login">' + esc(T.loginPrompt) + ' <a href="' + esc(C.urls.login) + '">' + esc(T.login) + '</a></p>' : '';
		var html = (C.preview ? root.querySelector('.zsc-preview-banner').outerHTML : '') +
			// Zipsip brand with a "fast checkout" promise; the store stays named underneath so the shopper knows where they buy.
			'<header class="zsc-header zsc-brandbar"><div class="zsc-brand">' +
				'<span class="zsc-bolt" aria-hidden="true"><svg viewBox="0 0 24 24" width="18" height="18"><path fill="currentColor" d="M13 2 4 14h6l-1 8 9-12h-6z"/></svg></span>' +
				'<span class="zsc-brand-name">Zipsip</span><span class="zsc-fast">' + esc(T.fastCheckout) + '</span></div>' +
				'<span class="zsc-lock" aria-hidden="true">&#128274;</span><span class="zsc-secure">' + esc(T.secure) + '</span></header>' +
			'<div class="zsc-promo"><span class="zsc-promo-txt">' + esc(T.fastPromo) + '</span>' +
				'<span class="zsc-at">' + logo + '</span></div>' +
			'<div class="zsc-notice" id="zsc-notice" role="alert" hidden></div>' +
			'<button type="button" class="zsc-summary-toggle" id="zsc-summary-toggle" aria-expanded="false" aria-controls="zsc-summary">' +
			'<span class="zsc-st-label">' + esc(T.showSummary) + '</span><span class="zsc-st-total" id="zsc-st-total"></span></button>' +
			'<div class="zsc-grid">' +
			'<form class="zsc-main" id="zsc-form" novalidate>' +
			'<section class="zsc-card" aria-labelledby="zsc-h-contact"><h2 id="zsc-h-contact"><span class="zsc-num">1</span>' + esc(T.contact) + '</h2>' + login +
			field('phone', T.mobile, { type: 'tel', inputmode: 'tel', autocomplete: 'tel-national', maxlength: 15, prefix: '+91', required: true }) +
			'<div id="zsc-af" class="zsc-af" hidden></div>' +
			field('name', T.fullName, { autocomplete: 'name', maxlength: 120, required: true }) +
			field('email', T.email, { type: 'email', autocomplete: 'email', maxlength: 120, required: true }) +
			'</section>' +
			'<section class="zsc-card" aria-labelledby="zsc-h-ship"><h2 id="zsc-h-ship"><span class="zsc-num">2</span>' + esc(T.shipping) + '</h2>' +
			addressFields('s_') +
			'<div id="zsc-ai" class="zsc-ai" aria-live="polite" hidden></div>' +
			'<label class="zsc-check"><input type="checkbox" id="zsc-billing-same" checked> ' + esc(T.billingSame) + '</label>' +
			'<div id="zsc-billing" class="zsc-billing" hidden><h3>' + esc(T.billing) + '</h3>' + field('b_name', T.fullName, { autocomplete: 'billing name', maxlength: 120, required: true }) + addressFields('b_') + '</div>' +
			'</section>' +
			'<section class="zsc-card" aria-labelledby="zsc-h-delivery"><h2 id="zsc-h-delivery"><span class="zsc-num">3</span>' + esc(T.delivery) + '</h2><div id="zsc-rates" aria-live="polite"></div></section>' +
			'<section class="zsc-card" aria-labelledby="zsc-h-pay"><h2 id="zsc-h-pay"><span class="zsc-num">4</span>' + esc(T.payment) + '</h2><div id="zsc-payments" role="radiogroup" aria-labelledby="zsc-h-pay"></div>' +
			field('note', T.note, { textarea: true, maxlength: 500 }) +
			(C.terms ? '<label class="zsc-check" data-field="terms"><input type="checkbox" id="zsc-terms"> <a href="' + esc(C.terms.url) + '" target="_blank" rel="noopener">' + esc(T.terms) + '</a></label><p class="zsc-err" id="zsc-terms-err" role="alert"></p>' : '') +
			'<button type="submit" class="zsc-place" id="zsc-place" disabled>' + esc(T.place) + '</button>' +
			'<p class="zsc-alt"><a href="' + esc(C.urls.cart) + '">&larr; ' + esc(T.backToCart) + '</a> &middot; <a href="' + esc(C.urls.native) + '">' + esc(T.useNative) + '</a></p>' +
			'</section>' +
			'</form>' +
			'<aside class="zsc-summary" id="zsc-summary" aria-labelledby="zsc-h-summary"><div class="zsc-card"><h2 id="zsc-h-summary">' + esc(T.summary) + '</h2><div id="zsc-items"></div>' +
			'<div class="zsc-coupon"><div class="zsc-coupon-row">' + field('coupon', T.coupon, { maxlength: 60 }) + '<button type="button" class="zsc-btn-secondary" id="zsc-apply">' + esc(T.apply) + '</button></div><div id="zsc-coupons"></div></div>' +
			'<dl class="zsc-totals" id="zsc-totals"></dl></div></aside>' +
			'</div>';
		root.innerHTML = html;
	}

	// ------------------------------------------------------------------------------------------ geography

	function fillCountries(prefix, list) {
		var sel = $('#zsc-' + prefix + 'country');
		var keys = Object.keys(list);
		sel.innerHTML = keys.map(function (k) { return '<option value="' + esc(k) + '">' + esc(list[k]) + '</option>'; }).join('');
		sel.value = list[C.geo.default] ? C.geo.default : keys[0];
		if (keys.length === 1) { sel.closest('.zsc-field').classList.add('zsc-single'); }
	}

	function fillStates(prefix) {
		var country = $('#zsc-' + prefix + 'country').value;
		var wrap = $('[data-field="' + prefix + 'state"]');
		var old = $('#zsc-' + prefix + 'state');
		var current = old.value;
		var states = C.geo.states[country];
		var replacement;
		if (states) {
			replacement = document.createElement('select');
			replacement.innerHTML = '<option value="">' + esc(T.select) + '</option>' + Object.keys(states).map(function (k) {
				return '<option value="' + esc(k) + '">' + esc(states[k]) + '</option>';
			}).join('');
		} else {
			replacement = document.createElement('input');
			replacement.type = 'text';
			replacement.placeholder = ' ';
			replacement.maxLength = 80;
		}
		replacement.id = old.id; replacement.name = old.name;
		replacement.setAttribute('autocomplete', old.getAttribute('autocomplete') || '');
		replacement.setAttribute('aria-describedby', old.getAttribute('aria-describedby') || '');
		old.parentNode.replaceChild(replacement, old);
		if (current) { replacement.value = current; }
		wrap.classList.toggle('zsc-has-value', !!replacement.value);
		var pinLabel = $('label[for="zsc-' + prefix + 'postcode"]');
		if (pinLabel) { pinLabel.textContent = country === 'IN' ? T.pincode : T.postcode; }
		bindFloat(replacement);
	}

	// ------------------------------------------------------------------------------------------ form values

	function val(id) { var el = $('#zsc-' + id); return el ? String(el.value || '').trim() : ''; }
	function setVal(id, v) {
		var el = $('#zsc-' + id);
		if (!el) { return; }
		el.value = v === undefined || v === null ? '' : v;
		var f = el.closest('.zsc-field');
		if (f) { f.classList.toggle('zsc-has-value', !!el.value); }
	}

	function splitName(full) {
		var parts = full.replace(/\s+/g, ' ').trim().split(' ');
		var first = parts.shift() || '';
		return { first: first, last: parts.join(' ') };
	}

	function phoneValue() {
		var digits = val('phone').replace(/\D/g, '');
		if ($('#zsc-s_country').value === 'IN' || !C.geo.shipping[$('#zsc-s_country').value]) {
			digits = digits.replace(/^(91|0)(?=\d{10}$)/, '');
			return digits.length === 10 ? '+91' + digits : digits;
		}
		return digits;
	}

	function address(prefix, nameId) {
		var n = splitName(val(nameId));
		var landmark = val(prefix + 'landmark');
		var line2 = val(prefix + 'street') + (landmark ? ', ' + T.landmarkPrefix + ' ' + landmark : '');
		return {
			first_name: n.first, last_name: n.last, company: '',
			address_1: val(prefix + 'house'), address_2: line2.slice(0, 200),
			city: val(prefix + 'city'), state: val(prefix + 'state'),
			postcode: val(prefix + 'postcode').replace(/\s+/g, '').toUpperCase(),
			country: val(prefix + 'country'), phone: phoneValue()
		};
	}

	function payload() {
		var shipping = address('s_', 'name');
		var billing = $('#zsc-billing-same').checked ? Object.assign({}, shipping) : address('b_', 'b_name');
		billing.email = val('email');
		billing.phone = phoneValue();
		return { billing: billing, shipping: shipping };
	}

	/** Mobile number and address always start empty, so a shared device never shows someone else's details. A
	 * logged-in customer gets their account name and email. */
	function prefill(cart) {
		if (!C.loggedIn) { return; }
		var b = cart.billing_address || {};
		var name = ((b.first_name || '') + ' ' + (b.last_name || '')).trim();
		if (name) { setVal('name', name); }
		if (b.email) { setVal('email', b.email); }
	}

	// ------------------------------------------------------------------------------------------ validation

	var rules = {
		phone: function () {
			var d = val('phone').replace(/\D/g, '').replace(/^(91|0)(?=\d{10}$)/, '');
			if (!d) { return T.required; }
			if ($('#zsc-s_country').value === 'IN' ? !/^[6-9]\d{9}$/.test(d) : d.length < 6) { return T.invalidPhone; }
			return '';
		},
		name: function () {
			var n = splitName(val('name'));
			if (!n.first) { return T.required; }
			return C.rules.last_name && !n.last ? T.invalidName : '';
		},
		email: function () {
			var e = val('email');
			if (!e) { return T.required; }
			return /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(e) ? '' : T.invalidEmail;
		}
	};
	function addressRules(prefix) {
		rules[prefix + 'postcode'] = function () {
			var p = val(prefix + 'postcode');
			if (!p) { return T.required; }
			return val(prefix + 'country') === 'IN' && !/^[1-9]\d{5}$/.test(p.replace(/\s/g, '')) ? T.invalidPin : '';
		};
		['house', 'street', 'city'].forEach(function (k) { rules[prefix + k] = function () { return val(prefix + k) ? '' : T.required; }; });
		rules[prefix + 'state'] = function () {
			return C.geo.states[val(prefix + 'country')] && !val(prefix + 'state') ? T.required : '';
		};
	}
	addressRules('s_');
	addressRules('b_');
	rules.b_name = function () { var n = splitName(val('b_name')); return n.first ? '' : T.required; };

	function showError(id, msg) {
		var f = $('[data-field="' + id + '"]');
		var e = $('#zsc-' + id + '-err');
		if (f) { f.classList.toggle('zsc-invalid', !!msg); }
		if (e) { e.textContent = msg || ''; }
		var input = $('#zsc-' + id);
		if (input) { input.setAttribute('aria-invalid', msg ? 'true' : 'false'); }
	}

	function check(id) {
		var msg = rules[id] ? rules[id]() : '';
		showError(id, msg);
		return !msg;
	}

	function activeFields() {
		var ids = ['phone', 'name', 'email', 's_postcode', 's_house', 's_street', 's_city', 's_state'];
		if (!$('#zsc-billing-same').checked) {
			ids = ids.concat(['b_name', 'b_postcode', 'b_house', 'b_street', 'b_city', 'b_state']);
		}
		return ids;
	}

	function validateAll() {
		var first = null;
		activeFields().forEach(function (id) { if (!check(id) && !first) { first = id; } });
		if (C.terms) {
			var ok = $('#zsc-terms').checked;
			$('#zsc-terms-err').textContent = ok ? '' : T.termsRequired;
			if (!ok && !first) { first = 'terms'; }
		}
		if (first) {
			var el = $('#zsc-' + first);
			if (el) { el.focus(); el.scrollIntoView({ block: 'center', behavior: 'smooth' }); }
		}
		return !first;
	}

	/** True when the delivery address is complete enough for WooCommerce to calculate shipping. */
	function addressReady() {
		return ['s_postcode', 's_city', 's_state'].every(function (id) { return !(rules[id] && rules[id]()); });
	}

	// ------------------------------------------------------------------------------------------ notices

	function notice(msg, kind) {
		var n = $('#zsc-notice');
		if (!msg) { n.hidden = true; n.textContent = ''; return; }
		n.className = 'zsc-notice zsc-' + (kind || 'info');
		n.textContent = msg;
		n.hidden = false;
		if (kind === 'error') { n.scrollIntoView({ block: 'center', behavior: 'smooth' }); }
	}

	// ------------------------------------------------------------------------------------------ summary

	function renderSummary() {
		var cart = state.cart;
		var items = cart.items.map(function (it) {
			var img = it.images && it.images[0] ? '<img src="' + esc(it.images[0].thumbnail || it.images[0].src) + '" alt="' + esc(plain(it.images[0].alt || it.name)) + '" loading="lazy">' : '<span class="zsc-noimg"></span>';
			var variation = (it.variation || []).map(function (v) { return esc(plain(v.attribute)) + ': ' + esc(plain(v.value)); }).join(', ');
			var extra = (it.item_data || []).map(function (d) { return esc(plain(d.name || d.key)) + ': ' + esc(plain(d.display || d.value)); }).join(', ');
			var limits = it.quantity_limits || {};
			var editable = limits.editable !== false && !it.sold_individually;
			var step = limits.multiple_of || 1;
			var qty = editable
				? '<div class="zsc-qty" role="group" aria-label="' + esc(T.qty) + '"><button type="button" data-qty="' + esc(it.key) + '" data-delta="-' + step + '" aria-label="-"' + (it.quantity - step < (limits.minimum || 1) ? ' disabled' : '') + '>&minus;</button>' +
					'<span aria-live="polite">' + esc(it.quantity) + '</span><button type="button" data-qty="' + esc(it.key) + '" data-delta="' + step + '" aria-label="+"' + (limits.maximum && it.quantity + step > limits.maximum ? ' disabled' : '') + '>+</button></div>'
				: '<span class="zsc-qty-fixed">&times; ' + esc(it.quantity) + '</span>';
			var regular = it.prices && it.prices.regular_price !== it.prices.price ? '<s>' + esc(money(it.prices.regular_price)) + '</s> ' : '';
			return '<div class="zsc-item"><div class="zsc-thumb">' + img + '<span class="zsc-badge">' + esc(it.quantity) + '</span></div>' +
				'<div class="zsc-item-body"><p class="zsc-item-name">' + esc(plain(it.name)) + '</p>' +
				(variation ? '<p class="zsc-item-meta">' + variation + '</p>' : '') + (extra ? '<p class="zsc-item-meta">' + extra + '</p>' : '') +
				'<p class="zsc-item-meta">' + regular + esc(money(it.prices.price)) + '</p>' +
				'<div class="zsc-item-actions">' + qty + '<button type="button" class="zsc-link" data-remove="' + esc(it.key) + '">' + esc(T.remove) + '</button></div></div>' +
				'<div class="zsc-item-total">' + esc(money(it.totals.line_subtotal)) + '</div></div>';
		}).join('');
		$('#zsc-items').innerHTML = items;

		$('#zsc-coupons').innerHTML = (cart.coupons || []).map(function (c) {
			return '<span class="zsc-chip">' + esc(c.code.toUpperCase()) + ' <button type="button" data-coupon="' + esc(c.code) + '" aria-label="' + esc(T.remove + ' ' + c.code) + '">&times;</button></span>';
		}).join('');

		var t = cart.totals;
		var rows = [[T.subtotal, money(t.total_items)]];
		if (parseInt(t.total_discount, 10) > 0) { rows.push([T.discount, '−' + money(t.total_discount), 'zsc-discount']); }
		if (parseInt(t.total_fees, 10) > 0) { rows.push([T.fees, money(t.total_fees)]); }
		if (cart.needs_shipping) {
			rows.push([T.shippingCost, cart.has_calculated_shipping ? (parseInt(t.total_shipping, 10) > 0 ? money(t.total_shipping) : T.free) : '—']);
		}
		(t.tax_lines || []).forEach(function (l) { rows.push([plain(l.name) || T.tax, money(l.price)]); });
		if (!(t.tax_lines || []).length && parseInt(t.total_tax, 10) > 0) { rows.push([T.tax, money(t.total_tax)]); }
		$('#zsc-totals').innerHTML = rows.map(function (r) { return '<div class="' + (r[2] || '') + '"><dt>' + esc(r[0]) + '</dt><dd>' + esc(r[1]) + '</dd></div>'; }).join('') +
			'<div class="zsc-grand"><dt>' + esc(T.total) + '</dt><dd>' + esc(money(t.total_price)) + '</dd></div>';
		$('#zsc-st-total').textContent = money(t.total_price);
	}

	// ------------------------------------------------------------------------------------------ shipping

	function renderShipping() {
		var cart = state.cart;
		var box = $('#zsc-rates');
		if (!cart.needs_shipping) {
			$('#zsc-h-delivery').closest('section').hidden = true;
			return;
		}
		if (!addressReady() || !cart.has_calculated_shipping) {
			box.innerHTML = '<p class="zsc-muted">' + esc(T.enterAddress) + '</p>';
			return;
		}
		var packages = cart.shipping_rates || [];
		var any = packages.some(function (p) { return p.shipping_rates && p.shipping_rates.length; });
		if (!any) {
			box.innerHTML = '<p class="zsc-warn">' + esc(T.noRates) + '</p>';
			return;
		}
		box.innerHTML = packages.map(function (p) {
			var head = packages.length > 1 ? '<p class="zsc-package">' + esc(plain(p.name)) + '</p>' : '';
			return head + p.shipping_rates.map(function (r) {
				var price = parseInt(r.price, 10) > 0 ? money(r.price, r) : T.free;
				var eta = r.delivery_time ? '<span class="zsc-opt-sub">' + esc(plain(r.delivery_time)) + '</span>' : (r.description ? '<span class="zsc-opt-sub">' + esc(plain(r.description)) + '</span>' : '');
				return '<label class="zsc-option' + (r.selected ? ' zsc-selected' : '') + '"><input type="radio" name="zsc-rate-' + esc(p.package_id) + '" data-package="' + esc(p.package_id) + '" value="' + esc(r.rate_id) + '"' + (r.selected ? ' checked' : '') + '>' +
					'<span class="zsc-opt-main"><span class="zsc-opt-title">' + esc(plain(r.name)) + '</span>' + eta + '</span><span class="zsc-opt-price">' + esc(price) + '</span></label>';
			}).join('');
		}).join('');
	}

	function addressKey() {
		var p = payload();
		return JSON.stringify([p.shipping.country, p.shipping.postcode, p.shipping.state, p.shipping.city, p.shipping.address_1, p.shipping.address_2, p.billing.country, p.billing.postcode, p.billing.email, p.billing.phone]);
	}

	/** Send the customer's address to WooCommerce so it recalculates shipping, taxes and payment availability. */
	var pushCustomer = debounce(function (force) {
		if (state.placing) { return; }
		if (!addressReady()) { renderShipping(); return; }
		var key = addressKey();
		if (!force && key === state.lastAddressKey) { return; }
		state.lastAddressKey = key;
		var p = payload();
		$('#zsc-rates').classList.add('zsc-loading');
		mutate('cart/update-customer', { billing_address: p.billing, shipping_address: p.shipping }).then(function () {
			$('#zsc-rates').classList.remove('zsc-loading');
		});
	}, 500);

	// ------------------------------------------------------------------------------------------ payments

	function allowedPayments() {
		var ids = state.cart.payment_methods || [];
		return ids.filter(function (id) { return C.gateways[id] && C.gateways[id].supported; });
	}

	function renderPayments() {
		var box = $('#zsc-payments');
		if (!state.cart.needs_payment) {
			box.innerHTML = '';
			state.payment = '';
			return;
		}
		var ids = allowedPayments();
		if (ids.indexOf(state.payment) === -1) { state.payment = ids[0] || ''; }
		var hidden = (state.cart.payment_methods || []).some(function (id) { return C.gateways[id] && !C.gateways[id].supported; });
		box.innerHTML = (ids.length ? ids.map(function (id) {
			var g = C.gateways[id];
			return '<label class="zsc-option' + (id === state.payment ? ' zsc-selected' : '') + '"><input type="radio" name="zsc-payment" value="' + esc(id) + '"' + (id === state.payment ? ' checked' : '') + '>' +
				'<span class="zsc-opt-main"><span class="zsc-opt-title">' + esc(g.title) + '</span>' + (g.description ? '<span class="zsc-opt-sub">' + esc(g.description) + '</span>' : '') + '</span></label>';
		}).join('') : '<p class="zsc-warn">' + esc(T.noPayment) + '</p>') +
			(hidden ? '<p class="zsc-muted">' + esc(T.morePayment) + ' <a href="' + esc(C.urls.native) + '">' + esc(T.useNative) + '</a></p>' : '');
	}

	function renderPlaceButton() {
		var b = $('#zsc-place');
		var needsPay = state.cart.needs_payment;
		var ok = !state.placing && (!needsPay || state.payment) && !(state.cart.needs_shipping && addressReady() && state.cart.has_calculated_shipping && !hasRates());
		b.disabled = !ok;
		var offline = ['cod', 'bacs', 'cheque'].indexOf(state.payment) !== -1; // paid later: "Pay" would mislead
		var label = state.placing ? T.placing : (needsPay && state.payment && !offline ? T.pay + ' ' + money(state.cart.totals.total_price) : T.place);
		b.textContent = label;
		b.setAttribute('aria-busy', state.placing ? 'true' : 'false');
	}

	function hasRates() {
		return (state.cart.shipping_rates || []).some(function (p) { return p.shipping_rates && p.shipping_rates.length; });
	}

	// ------------------------------------------------------------------------------------------ Address Fill

	// Address Fill inside Zipsip Checkout. A valid mobile number starts it by itself: a device that verified this number
	// before (trusted session, up to 30 days) gets its saved addresses straight away; any other device gets a code sent
	// automatically and verifies it in place. Saved addresses come as a dropdown under the number; ignoring it (or
	// choosing "new address") keeps the form free for a new address, which the customer may save.
	var OTP_LEN = 6;
	var RESEND_S = 30;
	var afTimer = null;

	function afIdle() {
		return { step: 'idle', phone: '', items: [], selected: '', busy: '', canSave: false, message: '', resendAt: 0 };
	}

	function phoneDigits() {
		var d = val('phone').replace(/\D/g, '').replace(/^(91|0)(?=\d{10}$)/, '');
		return /^[6-9]\d{9}$/.test(d) && $('#zsc-s_country').value === 'IN' ? d : '';
	}

	function prettyPhone(d) { return '+91 ' + d.slice(0, 5) + ' ' + d.slice(5); }

	function fmt(s, v) { return String(s || '').replace('%s', v); }

	function renderAF() {
		if (!AF) { return; }
		var box = $('#zsc-af');
		var s = state.af;
		var A = AF.i18n || {};
		var html = '';
		clearInterval(afTimer);
		if (s.step === 'checking' || s.step === 'verifying') {
			html = '<p class="zsc-af-status"><span class="zsc-dot-spin" aria-hidden="true"></span>' + esc(s.step === 'checking' ? T.afChecking : T.afVerifying) + '</p>';
		} else if (s.step === 'wait') {
			html = '<p class="zsc-af-status"><span class="zsc-dot-spin" aria-hidden="true"></span><span id="zsc-af-wait"></span></p>';
		} else if (s.step === 'code') {
			var boxes = '';
			for (var i = 0; i < OTP_LEN; i++) {
				boxes += '<input type="text" class="zsc-otp-d" data-i="' + i + '" inputmode="numeric" pattern="[0-9]*" maxlength="' + OTP_LEN + '"' +
					(i === 0 ? ' autocomplete="one-time-code"' : ' autocomplete="off"') + ' aria-label="' + esc(fmt(T.afDigit, i + 1)) + '">';
			}
			html = '<p class="zsc-af-title">' + esc(fmt(T.afCodeSent, prettyPhone(s.phone))) +
				' <button type="button" class="zsc-link" id="zsc-af-change">' + esc(A.change) + '</button></p>' +
				'<div class="zsc-otp" role="group" aria-label="' + esc(A.code) + '">' + boxes + '</div>' +
				'<p class="zsc-af-links" id="zsc-af-resend-row"></p>';
		} else if (s.step === 'list') {
			html = '<p class="zsc-af-title"><span class="zsc-ok">&#10003; ' + esc(fmt(T.afVerifiedAs, prettyPhone(s.phone))) + '</span>' +
				' <button type="button" class="zsc-link" id="zsc-af-logout">' + esc(A.signout) + '</button></p>';
			if (s.items.length) {
				// Amazon-style: every saved address in full, as a card to tap. The verified customer sees their own addresses.
				html += '<p class="zsc-af-head">' + esc(T.afSavedCount) + '</p><div class="zsc-af-list" role="radiogroup" aria-label="' + esc(T.afChoose) + '">' +
					s.items.map(function (it) {
						var on = s.selected === it.id;
						var line = [it.line1, it.line2, it.landmark, it.city].filter(Boolean).join(', ');
						var region = [it.state_name || it.state, it.postcode].filter(Boolean).join(' ');
						return '<label class="zsc-af-card' + (on ? ' zsc-selected' : '') + (s.busy === it.id ? ' zsc-busy' : '') + '">' +
							'<input type="radio" name="zsc-af-pick" class="zsc-af-pick" value="' + esc(it.id) + '"' + (on ? ' checked' : '') + '>' +
							'<span class="zsc-af-body"><span class="zsc-af-name">' + esc(it.name || '') +
							(it.label ? ' <span class="zsc-af-tag">' + esc(it.label) + '</span>' : '') +
							(it.is_default ? ' <span class="zsc-af-tag zsc-af-def">' + esc(A['default']) + '</span>' : '') + '</span>' +
							'<span class="zsc-af-addr">' + esc(line) + (region ? '<br>' + esc(region) : '') + '</span></span></label>';
					}).join('') +
					'<label class="zsc-af-card zsc-af-new' + (s.selected === '__new' ? ' zsc-selected' : '') + '">' +
					'<input type="radio" name="zsc-af-pick" class="zsc-af-pick" value="__new"' + (s.selected === '__new' ? ' checked' : '') + '>' +
					'<span class="zsc-af-body"><span class="zsc-af-name">+ ' + esc(T.afNew) + '</span><span class="zsc-af-addr">' + esc(T.afNewSub) + '</span></span></label></div>';
			} else if (AF.retrieval) {
				html += '<p class="zsc-muted">' + esc(T.afNoSaved) + '</p>';
			}
			if (s.canSave && (!s.selected || s.selected === '__new')) {
				html += '<p class="zsc-fine zsc-af-notice">' + esc(A.notice) + '</p>';
			}
		}
		if (s.message) {
			html += '<p class="zsc-err">' + esc(s.message) + (s.step === 'idle' && s.phone ? ' <button type="button" class="zsc-link" id="zsc-af-retry">' + esc(A.resend) + '</button>' : '') + '</p>';
		}
		box.innerHTML = html;
		box.hidden = !html;
		if (s.step === 'code') { tickResend(); afTimer = setInterval(tickResend, 1000); }
		if (s.step === 'wait') { tickWait(); afTimer = setInterval(tickWait, 1000); }
	}

	/** The service asked to wait before another code (the same number had one moments ago): count down, then send. */
	function tickWait() {
		var left = Math.ceil((state.af.resendAt - Date.now()) / 1000);
		var el = $('#zsc-af-wait');
		if (!el || state.af.step !== 'wait') { clearInterval(afTimer); return; }
		if (left > 0) { el.textContent = fmt(T.afSendIn, left); return; }
		clearInterval(afTimer);
		afSendCode(state.af.phone);
	}

	function tickResend() {
		var row = $('#zsc-af-resend-row');
		if (!row) { clearInterval(afTimer); return; }
		var left = Math.ceil((state.af.resendAt - Date.now()) / 1000);
		if (left > 0) {
			row.innerHTML = '<span class="zsc-muted">' + esc(fmt(T.afResendIn, left)) + '</span>';
		} else if (!$('#zsc-af-resend')) {
			clearInterval(afTimer);
			row.innerHTML = '<button type="button" class="zsc-link" id="zsc-af-resend">' + esc((AF.i18n || {}).resend) + '</button>';
		}
	}

	function afMessage(res) {
		var A = AF.i18n || {};
		var code = res.data && res.data.code;
		if (code === 'invalid_code') { return A.invalidCode; }
		if (code === 'rate_limited') { return A.wait; }
		if (code === 'invalid_input') { return A.invalidPhone; }
		return A.unavailable;
	}

	function afLoadAddresses(phone) {
		return zs('af', 'GET', 'addresses').then(function (res) {
			if (phone !== state.af.phone) { return; }
			if (res.status === 200 && res.data.ok) {
				state.af.items = res.data.items || [];
				state.af.canSave = true;
				state.af.selected = '';
				state.af.step = 'list';
				// Fill the default (else the most recent) address at once; the customer can tap another card.
				var first = state.af.items.filter(function (it) { return it.is_default; })[0] || state.af.items[0];
				if (first) { renderAF(); return afSelect(first.id); }
			} else if (res.status === 401) {
				return afSendCode(phone);
			} else {
				state.af.step = 'idle';
				state.af.message = afMessage(res);
			}
			renderAF();
		});
	}

	/** Runs when the field holds a valid number that is not the one already handled. */
	function afStart(d) {
		state.af = afIdle();
		state.af.phone = d;
		state.af.step = 'checking';
		renderAF();
		var recognise = AF.hasSession ? zs('af', 'POST', 'recognize', { phone: d }) : Promise.resolve({ status: 0, data: {} });
		return recognise.then(function (rec) {
			if (d !== state.af.phone) { return; }
			if (rec.status === 200 && rec.data.match) { return afLoadAddresses(d); }
			return afSendCode(d);
		});
	}

	function afSendCode(d) {
		state.af.message = '';
		state.af.step = 'checking';
		renderAF();
		return zs('af', 'POST', 'otp/send', { phone: d }).then(function (res) {
			if (d !== state.af.phone) { return; }
			var retry = res.data && res.data.code === 'rate_limited' ? parseInt(res.data.retry_after, 10) : 0;
			if (res.status === 200 && res.data.ok) {
				state.af.step = 'code';
				state.af.resendAt = Date.now() + RESEND_S * 1000;
			} else if (retry > 0 && retry <= 60) {
				state.af.step = 'wait';
				state.af.resendAt = Date.now() + retry * 1000;
			} else {
				state.af.step = 'idle';
				state.af.message = afMessage(res);
			}
			renderAF();
			var first = $('.zsc-otp-d'); if (first) { first.focus(); }
		});
	}

	function otpCode() { return $all('.zsc-otp-d').map(function (i) { return i.value; }).join(''); }

	function afVerify() {
		var code = otpCode();
		if (code.length !== OTP_LEN || state.af.step !== 'code') { return; }
		var d = state.af.phone;
		state.af.message = '';
		state.af.step = 'verifying';
		renderAF();
		return zs('af', 'POST', 'otp/verify', { code: code }).then(function (res) {
			if (d !== state.af.phone) { return; }
			if (res.status === 200 && res.data.ok) {
				AF.hasSession = true;
				return afLoadAddresses(d);
			}
			state.af.step = 'code';
			state.af.message = afMessage(res);
			renderAF();
			var first = $('.zsc-otp-d'); if (first) { first.focus(); }
		});
	}

	var addressInputs = ['s_house', 's_street', 's_landmark', 's_city', 's_state', 's_postcode'];

	function afSelect(id) {
		state.af.busy = id;
		renderAF();
		return zs('af', 'POST', 'addresses/' + encodeURIComponent(id) + '/select', {}).then(function (res) {
			state.af.busy = '';
			if (res.status !== 200 || !res.data.ok) { state.af.selected = ''; state.af.message = afMessage(res); renderAF(); return; }
			var a = res.data.address;
			var name = ((a.first_name || '') + ' ' + (a.last_name || '')).trim();
			if (name) { setVal('name', name); }
			if (a.country && C.geo.shipping[a.country]) { $('#zsc-s_country').value = a.country; fillStates('s_'); }
			var parts = String(a.address_2 || '').split(', ' + T.landmarkPrefix + ' ');
			setVal('s_house', a.address_1);
			setVal('s_street', parts[0]);
			setVal('s_landmark', parts[1] || '');
			setVal('s_city', a.city);
			setVal('s_state', a.state);
			setVal('s_postcode', a.postcode);
			state.af.selected = id;
			state.af.message = '';
			renderAF();
			['name', 's_house', 's_street', 's_city', 's_state', 's_postcode'].forEach(function (f) { if (val(f)) { check(f); } });
			pushCustomer(true);
			assessAddress();
		});
	}

	function afNewAddress() {
		var wasSaved = state.af.selected && state.af.selected !== '__new';
		state.af.selected = '__new';
		if (wasSaved) { addressInputs.forEach(function (f) { setVal(f, ''); }); }
		renderAF();
		var h = $('#zsc-s_house'); if (h) { h.focus(); }
	}

	/** Called on every edit of the mobile field. */
	function afPhoneChanged() {
		var d = phoneDigits();
		if (!d) {
			if (state.af.step !== 'idle' || state.af.message) { state.af = afIdle(); renderAF(); }
			return;
		}
		if (d !== state.af.phone) { afStart(d); }
	}

	function bindAF() {
		if (!AF) { return; }
		state.af = afIdle();
		root.addEventListener('click', function (e) {
			var t = e.target.closest('button');
			if (!t || !t.closest('#zsc-af')) { return; }
			if (t.id === 'zsc-af-resend' || t.id === 'zsc-af-retry') { if (state.af.phone) { afSendCode(state.af.phone); } }
			else if (t.id === 'zsc-af-change') { state.af = afIdle(); renderAF(); var p = $('#zsc-phone'); p.focus(); p.select(); }
			else if (t.id === 'zsc-af-logout') {
				zs('af', 'POST', 'logout', {}).then(function () {
					AF.hasSession = false;
					if (state.af.selected && state.af.selected !== '__new') { addressInputs.forEach(function (f) { setVal(f, ''); }); }
					state.af = afIdle(); setVal('phone', ''); renderAF(); $('#zsc-phone').focus();
				});
			}
		});
		root.addEventListener('change', function (e) {
			if (e.target.classList && e.target.classList.contains('zsc-af-pick')) {
				var v = e.target.value;
				if (v === '__new' || v === '') { afNewAddress(); } else if (v !== state.af.selected) { afSelect(v); }
			}
		});
		root.addEventListener('input', function (e) {
			if (!e.target.classList.contains('zsc-otp-d')) { return; }
			var inputs = $all('.zsc-otp-d');
			var i = parseInt(e.target.dataset.i, 10);
			var digits = e.target.value.replace(/\D/g, '');
			// One digit per box; a pasted or autofilled code spreads over the following boxes.
			if (!digits) { e.target.value = ''; return; }
			for (var k = 0; k < digits.length && i + k < inputs.length; k++) { inputs[i + k].value = digits.charAt(k); }
			var next = inputs[Math.min(i + digits.length, inputs.length - 1)];
			next.focus(); next.select();
			if (otpCode().length === OTP_LEN) { afVerify(); }
		});
		root.addEventListener('keydown', function (e) {
			if (!e.target.classList.contains('zsc-otp-d')) { return; }
			var inputs = $all('.zsc-otp-d');
			var i = parseInt(e.target.dataset.i, 10);
			if (e.key === 'Backspace' && !e.target.value && i > 0) { e.preventDefault(); inputs[i - 1].value = ''; inputs[i - 1].focus(); }
			else if (e.key === 'ArrowLeft' && i > 0) { inputs[i - 1].focus(); }
			else if (e.key === 'ArrowRight' && i < inputs.length - 1) { inputs[i + 1].focus(); }
			else if (e.key === 'Enter') { e.preventDefault(); afVerify(); }
		});
		root.addEventListener('focusin', function (e) { if (e.target.classList.contains('zsc-otp-d')) { e.target.select(); } });
	}

	// ------------------------------------------------------------------------------------------ Address Risk

	var assessAddress = debounce(function () {
		if (!AI) { return; }
		var a = address('s_', 'name');
		if (a.country !== 'IN' || !a.address_1 || !/^[1-9]\d{5}$/.test(a.postcode)) { return; }
		var key = JSON.stringify([a.address_1, a.address_2, a.city, a.state, a.postcode]);
		if (key === state.ai.key) { return; }
		state.ai.key = key;
		zs('ai', 'POST', 'assess', { address: a }).then(function (res) {
			var d = res.data || {};
			if (res.status !== 200 || !d.ok || d.status === 'waiting' || d.status === 'not_applicable') { $('#zsc-ai').hidden = true; return; }
			state.ai = { status: d.status, suggestions: d.suggestions || [], reasons: d.reasons || [], key: key, dismissed: false };
			renderAI();
		});
	}, 900);

	function renderAI() {
		var box = $('#zsc-ai');
		var s = state.ai;
		if (!AI || !s.status || s.dismissed) { box.hidden = true; return; }
		var html = '';
		if (s.suggestions.length) {
			html = '<p><strong>' + esc(T.didYouMean) + '</strong></p><ul>' + s.suggestions.map(function (x) {
				return '<li>' + esc(x.suggested) + (x.reason ? ' <span class="zsc-muted">(' + esc(x.reason) + ')</span>' : '') + '</li>';
			}).join('') + '</ul><div class="zsc-ai-actions"><button type="button" class="zsc-btn-secondary" id="zsc-ai-accept">' + esc(T.useSuggestion) + '</button>' +
				'<button type="button" class="zsc-link" id="zsc-ai-dismiss">' + esc(T.keepMine) + '</button></div>';
		} else if (s.reasons.length) {
			html = '<ul>' + s.reasons.map(function (r) { return '<li>' + esc(r.message) + '</li>'; }).join('') + '</ul>';
		} else if (s.status === 'HIGH_QUALITY') {
			html = '<p class="zsc-ok">&#10003; ' + esc(T.addressGood) + '</p>';
		}
		box.innerHTML = html ? '<p class="zsc-ai-title">' + esc(T.addressCheck) + '</p>' + html : '';
		box.hidden = !html;
	}

	function bindAI() {
		if (!AI) { return; }
		root.addEventListener('click', function (e) {
			var t = e.target.closest('button');
			if (!t) { return; }
			if (t.id === 'zsc-ai-accept') {
				var map = { address_1: 's_house', address_2: 's_street', city: 's_city', state: 's_state', postcode: 's_postcode' };
				state.ai.suggestions.forEach(function (x) { if (map[x.field]) { setVal(map[x.field], x.value); check(map[x.field]); } });
				zs('ai', 'POST', 'outcome', { outcome: 'accepted' });
				state.ai.dismissed = true;
				state.ai.key = '';
				renderAI();
				pushCustomer(true);
			} else if (t.id === 'zsc-ai-dismiss') {
				zs('ai', 'POST', 'outcome', { outcome: 'dismissed' });
				state.ai.dismissed = true;
				renderAI();
			}
		});
	}

	// ------------------------------------------------------------------------------------------ place order

	function detail(details, key) {
		var d = (details || []).filter(function (x) { return x.key === key; })[0];
		return d ? plain(d.value) : '';
	}

	function placeOrder(e) {
		e.preventDefault();
		if (state.placing) { return; }
		notice('');
		if (!validateAll()) { notice(T.fixErrors, 'error'); return; }
		if (state.cart.needs_payment && !state.payment) { notice(T.noPayment, 'error'); return; }
		var p = payload();
		state.placing = true;
		renderPlaceButton();
		root.classList.add('zsc-placing');
		// Let an in-flight cart update finish first, so WooCommerce checks out the cart the customer is looking at.
		Promise.resolve(state.inflight).catch(function () {}).then(function () {
			return api('POST', 'checkout', {
			billing_address: p.billing,
			shipping_address: p.shipping,
			customer_note: val('note'),
			payment_method: state.cart.needs_payment ? state.payment : '',
			payment_data: []
		});
		}).then(function (res) {
			var d = res.data || {};
			var result = d.payment_result || {};
			if (res.ok && result.redirect_url && result.payment_status !== 'failure' && result.payment_status !== 'error') {
				notice(T.redirecting, 'info');
				window.location.href = result.redirect_url; // gateway page or WooCommerce order confirmation
				return;
			}
			finishPlacing();
			if (res.ok && (result.payment_status === 'failure' || result.payment_status === 'error')) {
				notice(detail(result.payment_details, 'message') || T.paymentFailed, 'error');
				refreshCart();
				return;
			}
			if (!res.ok) {
				var params = d.data && d.data.params ? Object.keys(d.data.params).map(function (k) { return plain(d.data.params[k]); }).join(' ') : '';
				notice(params || errorMessage(res), 'error');
				refreshCart();
				return;
			}
			notice(T.genericError, 'error');
		}).catch(function () {
			// Unknown outcome (network dropped mid-request). Never resubmit automatically: check the cart first.
			finishPlacing();
			api('GET', 'cart').then(function (r) {
				if (r.ok && r.data.items && !r.data.items.length) {
					notice(T.orderPlacedMaybe, 'info');
					$('#zsc-place').disabled = true;
				} else {
					notice(T.uncertain, 'error');
					if (r.ok) { setCart(r.data); }
				}
			}).catch(function () { notice(T.uncertain, 'error'); });
		});
	}

	function finishPlacing() {
		state.placing = false;
		root.classList.remove('zsc-placing');
		renderPlaceButton();
	}

	function refreshCart() {
		return api('GET', 'cart').then(function (r) { if (r.ok) { setCart(r.data); } });
	}

	// ------------------------------------------------------------------------------------------ events

	function bindFloat(el) {
		var f = el.closest('.zsc-field');
		if (!f) { return; }
		var sync = function () { f.classList.toggle('zsc-has-value', !!el.value); };
		el.addEventListener('input', sync);
		el.addEventListener('change', sync);
		sync();
	}

	function bind() {
		$all('.zsc-field input, .zsc-field select, .zsc-field textarea').forEach(bindFloat);
		var addressIds = /^(s_|b_)/;
		root.addEventListener('focusout', function (e) {
			var id = (e.target.id || '').replace(/^zsc-/, '');
			if (rules[id] && e.target.value) { check(id); }
			if (addressIds.test(id) || id === 'email' || id === 'phone') { pushCustomer(false); }
			if (/^s_/.test(id)) { assessAddress(); }
		});
		root.addEventListener('input', function (e) {
			var id = (e.target.id || '').replace(/^zsc-/, '');
			var f = e.target.closest('.zsc-field');
			if (f && f.classList.contains('zsc-invalid')) { check(id); }
			if (id === 'phone' && AF) { afPhoneChanged(); }
			if (id === 's_postcode' && /^[1-9]\d{5}$/.test(e.target.value)) { pushCustomer(false); }
		});
		root.addEventListener('change', function (e) {
			var t = e.target;
			if (t.id === 'zsc-s_country' || t.id === 'zsc-b_country') {
				var pre = t.id === 'zsc-s_country' ? 's_' : 'b_';
				fillStates(pre);
				if (pre === 's_') { $('#zsc-phone-prefix').textContent = t.value === 'IN' ? '+91' : '+'; if (AF) { afPhoneChanged(); } }
				pushCustomer(false);
			} else if (/^zsc-(s_|b_)state$/.test(t.id)) {
				pushCustomer(false);
			} else if (t.id === 'zsc-billing-same') {
				$('#zsc-billing').hidden = t.checked;
				if (!t.checked && !val('b_name')) { setVal('b_name', val('name')); }
				pushCustomer(true);
			} else if (t.name === 'zsc-payment') {
				state.payment = t.value;
				renderPayments();
				renderPlaceButton();
			} else if (t.dataset && t.dataset.package !== undefined && t.type === 'radio') {
				mutate('cart/select-shipping-rate', { package_id: parseInt(t.dataset.package, 10), rate_id: t.value });
			} else if (t.id === 'zsc-terms') {
				$('#zsc-terms-err').textContent = '';
			}
		});
		root.addEventListener('click', function (e) {
			var b = e.target.closest('button');
			if (!b || state.busy) { return; }
			if (b.dataset.qty) {
				var it = state.cart.items.filter(function (x) { return x.key === b.dataset.qty; })[0];
				if (it) { mutate('cart/update-item', { key: it.key, quantity: it.quantity + parseInt(b.dataset.delta, 10) }).then(cartMessage); }
			} else if (b.dataset.remove) {
				mutate('cart/remove-item', { key: b.dataset.remove }).then(cartMessage);
			} else if (b.dataset.coupon) {
				mutate('cart/remove-coupon', { code: b.dataset.coupon }).then(cartMessage);
			} else if (b.id === 'zsc-apply') {
				applyCoupon();
			} else if (b.id === 'zsc-summary-toggle') {
				state.summaryOpen = !state.summaryOpen;
				root.classList.toggle('zsc-summary-open', state.summaryOpen);
				b.setAttribute('aria-expanded', state.summaryOpen ? 'true' : 'false');
				$('.zsc-st-label', b).textContent = state.summaryOpen ? T.hideSummary : T.showSummary;
			}
		});
		$('#zsc-coupon').addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); applyCoupon(); } });
		$('#zsc-form').addEventListener('submit', placeOrder);
	}

	function cartMessage(res) {
		if (res && !res.ok) { notice(errorMessage(res), 'error'); }
	}

	function applyCoupon() {
		var code = val('coupon');
		if (!code) { showError('coupon', T.required); return; }
		showError('coupon', '');
		mutate('cart/apply-coupon', { code: code }).then(function (res) {
			if (res.ok) { setVal('coupon', ''); } else { showError('coupon', errorMessage(res)); }
		});
	}

	// ------------------------------------------------------------------------------------------ boot

	function fail() {
		clearTimeout(bootTimer);
		root.innerHTML = '<div class="zsc-card zsc-fatal"><p>' + esc(T.loadFailed) + '</p><p><a class="zsc-place" href="' + esc(C.urls.native) + '">' + esc(T.useNative) + '</a></p></div>';
	}

	api('GET', 'cart').then(function (res) {
		if (!res.ok || !res.data || !res.data.items) { fail(); return; }
		clearTimeout(bootTimer);
		layout();
		fillCountries('s_', C.geo.shipping);
		fillCountries('b_', C.geo.billing);
		fillStates('s_');
		fillStates('b_');
		prefill(res.data);
		bind();
		bindAF();
		bindAI();
		state.cart = res.data;
		setCart(res.data);
		renderAF();
		if (addressReady()) { pushCustomer(true); assessAddress(); }
		root.classList.add('zsc-ready');
	}).catch(fail);
})();
