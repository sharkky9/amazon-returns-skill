"""The Amazon return flow as a Python state machine.

Every selector and click pattern here was verified end-to-end against a real
Amazon return on 2026-04-20 (order 111-7673885-2879415, DeWalt DCW620B).

Key lessons the DOM taught us:

1. **Amazon's return UI is pill-based, not dropdown-based.** Reason, detail,
   condition, and Yes/No questions are all `.pills-question-set` widgets.
   Clicking a pill requires a real pointer event (CDP `Input.dispatchMouseEvent`,
   exposed via the `click(x, y)` helper). DOM `.click()` does NOT fire the
   stiti-actor handler — it silently no-ops and the widget reports unselected.

2. **Step-transition Continue buttons use a specific pattern.** An
   `<input class="a-button-input stiti-actor">` with
   `data-event-type="...ContinueClicked"` lives inside a primary .a-button.
   The inner input must be clicked (coord or DOM both work). The final
   "Confirm your return" and "No, I want to return it" do NOT use this
   pattern — they're plain React handlers, coord-click the element directly.

3. **"Continue shopping" is a trap.** Once the return is submitted, the sidebar
   button flips from "Confirm your return" to "Continue shopping". Never treat
   any button with text "Continue" as generic — always filter by exact text.

4. **Free shipping options hide behind an expand link.** The anchor
   `a.show-all-method-options` inside a div with id ending
   `-show-all-method-option-link` reveals the remaining methods when clicked.

5. **The keep-item upsell modal appears AFTER clicking Confirm.** Amazon offers
   a partial refund to keep the item. Dismiss it with "No, I want to return it".

6. **QR code is on the confirmation page but behind a "Return code" button.**
   Click it to reveal a panel containing `<img src="https://trans-qrcode-images-na.s3.amazonaws.com/...">`.
"""
import json
import urllib.request
from pathlib import Path

from .common import (
    DROPOFF_DEFAULT, assert_ready_for_amazon, debug_screenshot, fail,
    goto, new_tab, js, wait, wait_for_load, wait_for_selector, wait_until,
    click, click_coords_of, page_info, page_text_snippet,
)

# === USER CONFIG — free shipping methods we accept, in preference order. ===
# Anything not on this whitelist is rejected — paid shipping is NEVER
# auto-selected even if no free option is offered. Reorder or prune to taste.
FREE_METHOD_WHITELIST = [
    # Text contains (lowercased) — ordered by user preference
    "whole foods",              # preferred #1
    "fedex",                    # preferred #2
    "the ups store",            # fallback (may be paid on some orders — we check "FREE")
    "ups store dropoff",
    "amazon stores",
    "staples",
]
# === END USER CONFIG ===


# ---------- Click primitives tuned to Amazon's stiti-actor widgets ----------

def _coord_click_first_visible(selector_fn_js: str, label: str = "element") -> bool:
    """Run JS to find a visible element and return its center coordinates,
    then fire a real CDP pointer event at those coords.

    `selector_fn_js` is a JS expression that returns an element or null.

    We scroll first, wait briefly for the browser to settle the scroll, then
    re-query the element's rect. Otherwise `scrollIntoView` starts scrolling
    but `getBoundingClientRect` can fire before the scroll completes, giving
    stale coordinates that land outside the actual button.
    """
    scrolled = js(f"""
    (() => {{
      const el = ({selector_fn_js});
      if (!el) return false;
      el.scrollIntoView({{block: 'center', inline: 'center', behavior: 'instant'}});
      return true;
    }})()
    """)
    if not scrolled:
        return False
    wait(0.2)  # let the scroll settle before re-measuring
    box = js(f"""
    (() => {{
      const el = ({selector_fn_js});
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return {{x: r.x + r.width/2, y: r.y + r.height/2, w: r.width, h: r.height}};
    }})()
    """)
    if not box or box["w"] < 1 or box["h"] < 1:
        return False
    click(int(box["x"]), int(box["y"]))
    wait(0.4)
    return True


def _click_pill_by_text(text: str) -> bool:
    """Click a pill/toggle/button whose visible text exactly matches `text`.

    Handles three widget patterns we've seen on Amazon returns:
    - `.a-button-toggle` with an inner `<input type="submit">` that carries
      the Amazon event handler (Yes/No condition questions)
    - `.pills-question-set` children — plain <span>/<div> that respond to
      real pointer events (reason / detail pills)
    - Regular `<a>` or `<button>` (text links like "Continue to return options")

    For all three, we find the element whose trimmed innerText equals the
    target, prefer a button-widget ancestor, and click. Toggle buttons get
    their inner input DOM-clicked (fires Amazon's form submission handler);
    other widgets get a real pointer event at the element's center.
    """
    needle = json.dumps(text)
    # Fast path: coord-click the center of a .a-button-toggle widget, then
    # verify the selection took. If not, retry once with a longer wait. Amazon's
    # actor framework only fires on real pointer events dispatched via CDP,
    # and occasionally loses the first click if the page is still settling.
    toggle_js = f"""
      (function() {{
        const toggles = Array.from(document.querySelectorAll('.a-button-toggle'));
        for (const t of toggles) {{
          if ((t.innerText || '').trim() !== {needle}) continue;
          if (!t.offsetParent) continue;
          return t;
        }}
        return null;
      }})()
    """
    check_js = f"""
      (function() {{
        const toggles = Array.from(document.querySelectorAll('.a-button-toggle'));
        for (const t of toggles) {{
          if ((t.innerText || '').trim() !== {needle}) continue;
          if (!t.offsetParent) continue;
          return t.classList.contains('a-button-selected');
        }}
        return null;
      }})()
    """
    is_toggle = js(toggle_js) is not None
    if is_toggle:
        for attempt in range(4):
            _coord_click_first_visible(toggle_js, f"toggle:{text}:{attempt}")
            wait(1.0)
            if js(check_js):
                return True
            # Second chance: try firing the DOM click on the inner input too —
            # belt and suspenders. Some toggle variants respond to one or the other.
            js(f"""
            (function() {{
              const toggles = Array.from(document.querySelectorAll('.a-button-toggle'));
              for (const t of toggles) {{
                if ((t.innerText || '').trim() !== {needle}) continue;
                if (!t.offsetParent) continue;
                const inp = t.querySelector('input');
                if (inp) inp.click();
                return;
              }}
            }})()
            """)
            wait(0.8)
            if js(check_js):
                return True
        # All retries failed — fall through to the slow path below
        debug_screenshot(f"toggle_failed_{text}")

    # Slow path: coord click on the widget root
    js_fn = f"""
      (function() {{
        const all = Array.from(document.querySelectorAll('span, div, button, a'));
        const matches = all.filter(el =>
          (el.innerText || '').trim() === {needle}
          && el.offsetParent
        );
        if (!matches.length) return null;
        // Prefer a .a-button-toggle / .a-button ancestor (real widget root)
        for (const m of matches) {{
          let a = m;
          for (let i = 0; i < 6 && a; i++) {{
            if (a.classList && (a.classList.contains('a-button-toggle') ||
                (a.classList.contains('a-button') && !a.classList.contains('a-button-dropdown')))) {{
              if (a.offsetParent && (a.innerText || '').trim() === {needle}) return a;
            }}
            a = a.parentElement;
          }}
        }}
        // Fallback: deepest match
        let best = matches[0], bestDepth = 0;
        for (const el of matches) {{
          let d = 0, p = el;
          while (p) {{ d++; p = p.parentElement; }}
          if (d > bestDepth) {{ bestDepth = d; best = el; }}
        }}
        return best;
      }})()
    """
    return _coord_click_first_visible(js_fn, f"pill:{text}")


def _click_visible_text(text: str, tags: str = "a, button, span, div, input") -> bool:
    """Click the visible element matching exact innerText/value.

    querySelectorAll returns ancestors before descendants in document order,
    so a naive `.find()` over a wrapping <div>/<span> would match the outer
    container instead of the real clickable leaf — and that wrapper's
    bounding rect can be collapsed or positioned somewhere unrelated,
    sending the coord click off to a bogus part of the page. Prefer the
    deepest (most-nested) match instead, same fix as `_click_pill_by_text`'s
    fallback path."""
    needle = json.dumps(text)
    js_fn = f"""
      (function() {{
        const all = Array.from(document.querySelectorAll({json.dumps(tags)}));
        const matches = all.filter(el => {{
          const t = (el.innerText || el.value || '').trim();
          return t === {needle} && el.offsetParent && el.children.length < 4;
        }});
        if (!matches.length) return null;
        let best = matches[0], bestDepth = -1;
        for (const el of matches) {{
          let d = 0, p = el;
          while (p) {{ d++; p = p.parentElement; }}
          if (d > bestDepth) {{ bestDepth = d; best = el; }}
        }}
        return best;
      }})()
    """
    return _coord_click_first_visible(js_fn, f"text:{text}")


def _click_rex_continue(event_type_suffix: str = "ContinueClicked") -> bool:
    """Click the primary Continue button that advances a stiti-actor step.

    Matches `input.a-button-input[data-event-type$="<suffix>"]`. Skips buttons
    inside an `aok-hidden` ancestor."""
    js_fn = f"""
      (function() {{
        const inputs = Array.from(document.querySelectorAll(
          'input.a-button-input[data-event-type$={json.dumps(event_type_suffix)}]'
        ));
        for (const inp of inputs) {{
          let hidden = false, a = inp;
          for (let i = 0; i < 6 && a; i++) {{
            if (a.classList && a.classList.contains('aok-hidden')) {{ hidden = true; break; }}
            a = a.parentElement;
          }}
          if (!hidden && inp.offsetParent) return inp;
        }}
        return null;
      }})()
    """
    if _coord_click_first_visible(js_fn, f"rex:{event_type_suffix}"):
        wait(1.5)
        wait_for_load(timeout=20)
        wait(1)
        return True
    return False


def _click_sidebar_button(exact_text: str, wait_after: float = 3.0) -> bool:
    """Click a sidebar button whose innerText equals `exact_text` (coord click).

    Used for buttons without the rex-actor event_type (e.g. the refund-method
    Continue, the Confirm-your-return button, the keep-item modal buttons).

    Prefers the deepest (most-nested) match — see `_click_visible_text` for
    why a naive first-match-in-document-order pick is wrong here."""
    js_fn = f"""
      (function() {{
        const all = Array.from(document.querySelectorAll('a, button, span, div, input'));
        const matches = all.filter(el => {{
          const t = (el.innerText || el.value || '').trim();
          return t === {json.dumps(exact_text)} && el.offsetParent && el.children.length < 4;
        }});
        if (!matches.length) return null;
        let best = matches[0], bestDepth = -1;
        for (const el of matches) {{
          let d = 0, p = el;
          while (p) {{ d++; p = p.parentElement; }}
          if (d > bestDepth) {{ bestDepth = d; best = el; }}
        }}
        return best;
      }})()
    """
    if _coord_click_first_visible(js_fn, f"sidebar:{exact_text}"):
        wait(wait_after)
        wait_for_load(timeout=20)
        wait(1)
        return True
    return False


# ---------- Step 1: open the return cart page ----------

def _open_return_url(return_url: str) -> None:
    info = page_info()
    if "amazon" in info.get("url", ""):
        goto(return_url)
    else:
        new_tab(return_url)
    wait_for_load(timeout=25)
    wait(2)
    assert_ready_for_amazon()


# ---------- Step 1b: quantity picker (multi-quantity line items) ----------

def _handle_quantity_picker() -> bool:
    """Amazon sometimes shows a 'How many of this item are you returning?'
    page before the reason page, for line items with quantity > 1 available.
    Selects the maximum available quantity in each dropdown present (return
    everything eligible, not just one unit), then clicks Continue.
    Returns True if the page was present and handled."""
    has_picker = js(r"""
    (() => {
      return document.querySelectorAll('select[id$="quantity-dropdown-widget-native"]').length > 0;
    })()
    """)
    if not has_picker:
        return False
    js(r"""
    (() => {
      const sels = document.querySelectorAll('select[id$="quantity-dropdown-widget-native"]');
      for (const sel of sels) {
        let best = null, bestN = -1;
        for (const opt of sel.options) {
          const n = parseInt(opt.text.trim(), 10);
          if (!isNaN(n) && n > bestN) { bestN = n; best = opt; }
        }
        if (best) {
          sel.value = best.value;
          sel.dispatchEvent(new Event('change', {bubbles: true}));
        }
      }
    })()
    """)
    wait(0.5)
    if not _click_visible_text("Continue"):
        raise fail("Quantity picker Continue not clickable.", "quantity_continue_missing")
    wait_for_load(timeout=15)
    wait(1)
    return True


# ---------- Step 2: select the item by name match ----------

def _select_item_by_name(item_name: str) -> bool:
    """Select the radio matching `item_name`. Returns True if a radio was
    clicked, False if the page has no item-selection radios (single-item
    orders skip this step and land directly on the reason page).

    Raises only if radios exist but none match — that means we're on the right
    page but targeting the wrong item."""
    # Count only VISIBLE item-selection radios. The name
    # `orc-item-selection-section-radio-button` is unfortunately also used by
    # the reason-pill widget's hidden internal inputs, so we need offsetParent
    # to distinguish a real item-selection page from a reason page.
    radio_count = js(r"""
      Array.from(document.querySelectorAll(
        'input[type="radio"][name="orc-item-selection-section-radio-button"]'
      )).filter(r => r.offsetParent !== null || (r.getBoundingClientRect().width > 0)).length
    """) or 0
    if radio_count == 0:
        # Single-item order — Amazon skipped the selection page
        return False

    tokens = [t for t in item_name.lower().split() if len(t) > 3]
    js_fn = f"""
      (function() {{
        const radios = Array.from(document.querySelectorAll(
          'input[type="radio"][name="orc-item-selection-section-radio-button"]'
        ));
        const tokens = {json.dumps(tokens)};
        let best = null, bestScore = 0;
        for (const r of radios) {{
          let c = r;
          for (let i = 0; i < 8 && c; i++) {{
            c = c.parentElement;
            if (c && (c.innerText || '').length > 20) break;
          }}
          if (!c) continue;
          const txt = (c.innerText || '').toLowerCase();
          let score = 0;
          for (const t of tokens) if (txt.includes(t)) score++;
          if (score > bestScore) {{ bestScore = score; best = r; }}
        }}
        return best;
      }})()
    """
    if not _coord_click_first_visible(js_fn, f"item:{item_name[:30]}"):
        raise fail(f"{radio_count} radios on page but none matched {item_name!r}.", "no_item_match")
    wait(0.5)
    return True


# ---------- Step 3: reason + detail pills ----------

def _set_reason_and_detail(reason: str, detail: str) -> None:
    if not _click_pill_by_text(reason):
        raise fail(f"Reason pill {reason!r} not found.", "reason_missing")
    wait(0.8)
    if not _click_pill_by_text(detail):
        raise fail(f"Detail pill {detail!r} not found.", "detail_missing")
    wait(0.5)
    if not _click_rex_continue("returnReasonContinueClicked"):
        raise fail("returnReasonContinue not clickable.", "reason_continue_missing")


# ---------- Step 4: condition question (optional — may not appear) ----------

def _answer_condition_question() -> None:
    """Amazon may ask 'Has the item's original packaging been opened?' — answer
    'No' by default.

    Detect the page by DOM (visible Yes/No `.a-button-toggle`) rather than
    innerText, because the body text starts with ~400 chars of skip-links and
    navigation before reaching any real content — a small text snippet misses
    the condition section entirely.

    Amazon hydrates the toggles slightly after render, so we wait up to 5s
    for a visible "No" toggle before attempting the click.
    """
    ready = wait_until(
        r"""
        (() => {
          const toggles = Array.from(document.querySelectorAll('.a-button-toggle'));
          return toggles.some(t => t.offsetParent && (t.innerText || '').trim() === 'No')
              && toggles.some(t => t.offsetParent && (t.innerText || '').trim() === 'Yes');
        })()
        """,
        timeout=5.0,
    )
    if not ready:
        return  # no condition Yes/No toggles — flow auto-advanced

    if _click_pill_by_text("No"):
        wait(0.8)
        _click_rex_continue("productConditionContinueClicked")


# ---------- Step 5: skip "How can we make it right?" upsell ----------

def _is_returnless_refund_page() -> bool:
    """True if Amazon has already issued the refund without a physical return.

    Signals: 'Your Return Summary' heading + 'processing your refund' text,
    or the sidebar showing 'Continue shopping' as its primary button (Amazon
    uses this after any terminal return state).
    """
    return bool(js(r"""
    (() => {
      const body = document.body.innerText || '';
      if (/Your Return Summary/i.test(body) && /processing your refund/i.test(body)) return true;
      if (/You don't need to return the item/i.test(body)) return true;
      return false;
    })()
    """))


def _skip_make_it_right() -> None:
    """Dismiss "How can we make it right?" / "Get Product Support" upsell
    interstitials. Amazon can chain more than one of these back-to-back (seen:
    make-it-right, then a separate manufacturer-support page) and both use the
    same "Continue to return options" button text, so loop until it's gone.

    Detected by DOM presence of a visible "Continue to return options" button,
    not by text snippet (the first 400 chars of body text are navigation,
    skip-links, and search-box chrome)."""
    for _ in range(3):
        has_button = js(r"""
        (() => {
          const all = Array.from(document.querySelectorAll('a, button, span, div'));
          return all.some(x => (x.innerText || '').trim() === 'Continue to return options' && x.offsetParent);
        })()
        """)
        if not has_button:
            return
        if not _click_visible_text("Continue to return options"):
            raise fail("Could not dismiss product-support upsell.", "make_it_right_stuck")
        wait_for_load(timeout=15)
        wait(1.5)


# ---------- Step 6: refund method (original payment) ----------

def _select_refund_original_payment() -> None:
    """Refund options include 'Replace', 'Amazon balance', and 'Refund to your
    Visa/Mastercard ending ...'. Click the card/original-payment option.
    """
    # Click the original-payment-method link/radio. Match anything starting with
    # "Refund to your" followed by a card brand keyword. Restrict to <a>/<button>
    # (not span/div) — querySelectorAll returns ancestors before descendants in
    # document order, so a wrapping <div> around the real <a> would otherwise
    # match first, and its collapsed/zero-size bounding rect sends the coord
    # click to a bogus location (e.g. off into an unrelated top-of-page widget).
    js_fn = r"""
      (function() {
        const all = Array.from(document.querySelectorAll('a, button'));
        return all.find(el => {
          const t = (el.innerText || '').trim();
          return /refund to your (Visa|Mastercard|Amex|American Express|Discover|debit|credit|card)/i.test(t)
              && el.offsetParent;
        }) || null;
      })()
    """
    if not _coord_click_first_visible(js_fn, "refund_original"):
        # Fallback: if only Amazon balance / replace were offered, pick balance
        if _click_pill_by_text("Refund to your Amazon account balance"):
            wait(0.5)
        else:
            raise fail("No original-payment refund option visible.", "no_refund_option")
    wait(0.6)
    # This page doesn't use the rex-actor Continue — it's a plain sidebar button
    if not _click_sidebar_button("Continue"):
        raise fail("Sidebar Continue after refund selection not clickable.", "refund_continue_missing")


# ---------- Step 7: expand shipping options and pick a free one ----------

def _expand_other_return_options() -> None:
    """Click the 'N OTHER RETURN OPTIONS' expand anchor, if present."""
    js_fn = r"""
      (function() {
        return document.querySelector('a.show-all-method-options') || null;
      })()
    """
    _coord_click_first_visible(js_fn, "expand_methods")
    wait(1.0)


def _select_free_whitelisted_method() -> str:
    """Select the first free method matching our whitelist. Returns the chosen
    method's first line of text. Raises if no free whitelisted option found."""
    _expand_other_return_options()

    whitelist_js = json.dumps(FREE_METHOD_WHITELIST)
    js_fn = rf"""
      (function() {{
        const wl = {whitelist_js};
        const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
        const cands = [];
        for (const r of radios) {{
          let c = r, txt = '';
          for (let i = 0; i < 6 && c; i++) {{
            c = c.parentElement;
            if (c && (c.innerText || '').length > 15) {{ txt = c.innerText; break; }}
          }}
          if (!txt) continue;
          const low = txt.toLowerCase();
          if (!/free/i.test(txt)) continue;          // free only
          if (/\$\d/.test(txt)) continue;              // price string means paid
          for (let wi = 0; wi < wl.length; wi++) {{
            if (low.includes(wl[wi])) {{
              cands.push({{radio: r, rank: wi, label: txt.split('\n')[0].slice(0, 100)}});
              break;
            }}
          }}
        }}
        cands.sort((a, b) => a.rank - b.rank);
        return cands[0] || null;
      }})()
    """
    # Two-step: read the candidate label for the return value, then click
    chosen = js(f"(() => {{ const c = {js_fn}; return c ? c.label : null; }})()")
    clicked = _coord_click_first_visible(
        f"(() => {{ const c = {js_fn}; return c ? c.radio : null; }})()",
        "free_method",
    )
    if not clicked:
        raise fail("No free whitelisted return method available on this return.", "no_free_whitelist")
    wait(0.5)
    _handle_dropoff_location_picker()
    return chosen or "unknown"


def _handle_dropoff_location_picker() -> bool:
    """Some free methods (FedEx Office, The UPS Store, ...) show a yellow
    "Choose dropoff location" pill after being selected. Until a location is
    picked, "Confirm your return" stays disabled — proceeding without
    handling this leaves the confirm click to land on a non-functional
    button, or misfire onto whatever's underneath.

    Opens the picker, and clicks "Dropoff here" on the top (closest, i.e.
    "Recommended"-sorted first) result. Returns True if the picker was
    present and handled."""
    has_picker = js(r"""
    (() => {
      const all = Array.from(document.querySelectorAll('a, button, span, div'));
      return all.some(el => (el.innerText || '').trim() === 'Choose dropoff location' && el.offsetParent);
    })()
    """)
    if not has_picker:
        return False
    if not _click_visible_text("Choose dropoff location"):
        raise fail("Could not open dropoff location picker.", "dropoff_picker_open_failed")
    wait(1.0)
    # The modal lists locations sorted nearest-first ("Recommended" filter is
    # the default). Multiple "Dropoff here" buttons exist, one per listed
    # location — take the first in visual (top-to-bottom) order, i.e. the
    # closest one, not just "the deepest DOM match" (which has no relation
    # to list order when there are many sibling matches).
    js_fn = r"""
      (function() {
        const btns = Array.from(document.querySelectorAll('a, button, span, div')).filter(el =>
          (el.innerText || '').trim() === 'Dropoff here' && el.offsetParent && el.children.length < 4
        );
        if (!btns.length) return null;
        btns.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
        return btns[0];
      })()
    """
    if not _coord_click_first_visible(js_fn, "dropoff_here_closest"):
        raise fail("Could not select a dropoff location from the picker.", "dropoff_picker_select_failed")
    wait(1.0)
    return True


# ---------- Step 8: confirm (with modal handling) ----------

def _confirm_and_dismiss_keep_upsell(dry_run: bool = False) -> bool:
    """Click 'Confirm your return'. If Amazon shows the keep-item upsell modal,
    click 'No, I want to return it'. Returns True if the return was actually
    submitted."""
    if dry_run:
        debug_screenshot("dry_run_pre_confirm")
        return False

    if not _click_sidebar_button("Confirm your return", wait_after=4):
        raise fail("Confirm your return button not clickable.", "confirm_missing")

    # Modal: "Would you like to keep the item and get a partial refund instead?"
    text = page_text_snippet(400).lower()
    if "keep the item" in text or "partial refund" in text:
        if not _click_visible_text("No, I want to return it"):
            raise fail("Keep-item modal shown but 'No, I want to return' not clickable.", "keep_modal_stuck")
        wait(4)
        wait_for_load(timeout=20)
        wait(2)
    return True


# ---------- Step 9: extract QR from confirmation page ----------

def _reveal_and_extract_qr(output_path: str) -> dict:
    """On the confirmation page, click the 'Return code' button to reveal the
    QR, then download the trans-qrcode-images S3 PNG."""
    # Reveal
    _click_visible_text("Return code")
    wait(1.0)

    info = js(r"""
    (() => {
      const imgs = Array.from(document.querySelectorAll('img'));
      const qr = imgs.find(i => /qrcode|qr_code|barcode/i.test(i.src || ''));
      if (qr) return {src: qr.src, strategy: 'src-match'};
      // Fallback: img inside an element whose heading says "Return code"
      const headings = Array.from(document.querySelectorAll('h1, h2, h3, h4, span, div'))
        .filter(el => (el.innerText || '').trim().toLowerCase() === 'return code' && el.offsetParent && el.children.length < 3);
      for (const h of headings) {
        let c = h;
        for (let i = 0; i < 6 && c; i++) {
          c = c.parentElement;
          const img = c?.querySelector('img');
          if (img) return {src: img.src, strategy: 'heading-near'};
        }
      }
      return null;
    })()
    """)
    if not info:
        return {"kind": "none", "url": None, "local_path": None}

    try:
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(info["src"], output_path)
        return {"kind": "qr", "url": info["src"], "local_path": output_path}
    except Exception as e:
        return {"kind": "qr_download_failed", "url": info["src"], "local_path": None, "error": str(e)}


def _extract_summary() -> dict:
    return js(r"""
    (() => {
      const body = document.body.innerText || '';
      const refund = body.match(/Total estimated refund\s*(\$[\d,]+\.\d{2})/i)
                  || body.match(/(\$[\d,]+\.\d{2})/);
      const deadline = body.match(/by\s+((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s*\d+(?:,?\s*\d{4})?)/i);
      const method = body.match(/Whole Foods[^\n]{0,60}/i)
                  || body.match(/(UPS|Amazon Stores|Staples)[^\n]{0,60}/i);
      return {
        refund_amount: refund ? refund[1] : null,
        drop_off_by: deadline ? deadline[1] : null,
        return_method: method ? method[0].trim().slice(0, 80) : null,
        url: location.href,
      };
    })()
    """) or {}


# ---------- Main entry ----------

def process_return(
    return_url: str,
    item_name: str,
    qr_output_path: str,
    reason: str = "Changed Mind",
    detail: str = "My needs changed",
    dropoff_hint: str = DROPOFF_DEFAULT,
    dry_run: bool = False,
) -> dict:
    """Process a single Amazon return end-to-end.

    Returns a dict suitable for PDF compilation. Raises only if something goes
    so wrong that the next-best action is to log the screenshot and move on."""
    result = {
        "item": item_name,
        "return_url": return_url,
        "status": "pending",
        "return_method": None,
        "refund_amount": None,
        "drop_off_by": None,
        "payment_method": None,
        "qr_path": None,
        "label_url": None,
        "confirmation_url": None,
        "notes": [],
    }

    try:
        _open_return_url(return_url)

        # Fast exit: not eligible
        text = page_text_snippet(1200).lower()
        if "not eligible" in text or ("return window" in text and "closed" in text):
            result["status"] = "not_eligible"
            result["notes"].append("Return window closed or item not eligible.")
            result["screenshot"] = debug_screenshot("not_eligible")
            return result

        _handle_quantity_picker()

        if _select_item_by_name(item_name):
            if not _click_rex_continue("itemSelectionContinueClicked"):
                raise fail("itemSelectionContinue not clickable after radio select.", "item_continue_missing")
        # else: single-item order — Amazon dropped us directly on the reason page

        _set_reason_and_detail(reason, detail)
        _answer_condition_question()
        _skip_make_it_right()

        # Returnless-refund path: for low-value items Amazon sometimes issues
        # the refund without requiring a physical return. The flow lands on a
        # "Your Return Summary" / "We are processing your refund" page with no
        # shipping-method or confirm button. Detect this and short-circuit.
        if _is_returnless_refund_page():
            summary = _extract_summary()
            result.update({
                "status": "success",
                "return_method": "Returnless refund",
                "refund_amount": summary.get("refund_amount"),
                "confirmation_url": summary.get("url"),
            })
            result["notes"].append("Amazon issued a returnless refund — no QR/label needed.")
            return result

        _select_refund_original_payment()
        chosen_method = _select_free_whitelisted_method()
        result["return_method"] = chosen_method

        if not _confirm_and_dismiss_keep_upsell(dry_run=dry_run):
            result["status"] = "dry_run"
            result["screenshot"] = debug_screenshot("dry_run_final")
            return result

        qr_info = _reveal_and_extract_qr(qr_output_path)
        summary = _extract_summary()

        result.update({
            "status": "success",
            "refund_amount": summary.get("refund_amount"),
            "drop_off_by": summary.get("drop_off_by"),
            "confirmation_url": summary.get("url"),
            "qr_path": qr_info.get("local_path"),
            "label_url": qr_info.get("url") if qr_info.get("kind") == "label_url" else None,
        })
        if summary.get("return_method"):
            # Prefer the confirmation-page phrasing over the pre-submit label
            result["return_method"] = summary["return_method"]
        if qr_info.get("kind") == "none":
            result["notes"].append(
                "Return submitted but no QR/label found on confirmation — "
                "Amazon may have emailed it instead."
            )
        return result

    except Exception as e:
        result["status"] = "failed"
        result["notes"].append(str(e))
        screenshot_path = getattr(e, "screenshot_path", None) or debug_screenshot("unexpected_failure")
        result["screenshot"] = screenshot_path
        return result
