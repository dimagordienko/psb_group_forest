"""Read-only, opt-in browser smoke test against the running Compose demo on loopback."""

import argparse
import base64
import json
import tempfile
from pathlib import Path

from tests.browser_notices import browser, poll


def verify(page, out, port=8080):
    base = f"http://127.0.0.1:{port}"
    inn = "2224139620"

    def wait(expr):
        return poll(lambda: page.js(f"Boolean({expr})"), expr, timeout=90)

    def shot(name):
        (out / (name + ".png")).write_bytes(
            base64.b64decode(page.call("Page.captureScreenshot", format="png")["data"])
        )

    page.call("Page.navigate", url=base + "/admin?view=stats")
    wait(
        "document.querySelector('#stats-content') && !document.querySelector('#stats-content').hidden"
    )
    admin = page.js("""({
        active: [...document.querySelectorAll('nav a[aria-current="page"]')].map(e=>e.id),
        period: document.querySelector('#stats-period .active')?.dataset.period,
        dataset: document.querySelector('#stats-dataset').value,
        cohort_visible: !document.querySelector('#rbc-cohort').hidden,
        live: document.querySelector('#news-outcomes').innerText,
        eis: document.querySelector('#eis-outcomes').innerText,
        error: !document.querySelector('#stats-error').hidden,
        csv_enabled: !document.querySelector('#stats-csv').disabled
    })""")
    assert (
        admin["active"] == ["stats-tab"] and not admin["error"] and admin["csv_enabled"]
    ), admin
    assert admin["dataset"] == "live" and admin["live"] and admin["eis"], admin
    # Expand the actual technical section before asserting visibility of timing metrics.
    page.js(
        "document.querySelector('.tech-details summary').click(); document.querySelector('#timing-summary').scrollIntoView()"
    )
    wait(
        "document.querySelector('#timing-summary table')?.getBoundingClientRect().height>0"
    )
    admin["timing"] = page.js("document.querySelector('#timing-summary').innerText")
    shot("admin-timing")
    page.call("Page.navigate", url=base + "/client?dataset=archive#events")
    wait(
        "typeof feedLoaded !== 'undefined' && feedLoaded && !feedError && document.querySelector('#rows [data-source]')"
    )
    assert page.js("document.querySelector('#dataset').value") == "archive"
    assert page.js("!document.querySelector('#policy,#policy-caption') && policy==='current'")
    page.js(
        f"document.querySelector('#search').value='{inn}';document.querySelector('#search').dispatchEvent(new Event('input',{{bubbles:true}}))"
    )
    modes = []
    for mode in ("current", "recorded", "current"):
        # Existing bookmarks still support historical results without a selector.
        page.call("Page.navigate", url=base + f"/client?dataset=archive&policy={mode}&inn={inn}#events")
        wait(f"typeof policy !== 'undefined' && policy==='{mode}' && feedLoaded && !feedError && document.querySelector('#rows [data-source]')")
        info = page.js("""({
            active:[...document.querySelectorAll('nav a[aria-current="page"]')].map(e=>e.hash),
            filter:document.querySelector('#search').value,
            policy,
            url:location.href,
            filtered_rows:document.querySelectorAll('#rows button[data-source]').length,
            total_products:signals.length,
            products_for_inn:signals.filter(r=>r.inn==='2224139620').map(r=>r.product)
        })""")
        assert (
            info["active"] == ["#events"]
            and info["filter"] == inn
            and info["policy"] == mode
        ), info
        assert (
            f"policy={mode}" in info["url"]
            and info["products_for_inn"]
            and info["filtered_rows"]
        ), info
        page.js("document.querySelector('#rows [data-source]').click()")
        wait(
            "document.querySelector('#signal-dialog[open]')?.getBoundingClientRect().height>0"
        )
        page.js("document.querySelector('#signal-dialog details summary')?.click()")
        dialog = page.js("document.querySelector('#signal-dialog').innerText")
        assert inn in dialog and "Применимость" in dialog, dialog[:400]
        info["policy_description_visible"] = (
            "Как в сохранённой выдаче" in dialog
            if mode == "recorded"
            else "Правила" in dialog
        )
        assert info["policy_description_visible"], dialog
        shot("client-" + mode)
        page.js("document.querySelector('#signal-dialog').close()")
        modes.append(info)
    assert modes[0]["total_products"] == modes[2]["total_products"], modes
    return {
        "browser": page.call("Browser.getVersion")["product"],
        "admin": admin,
        "client": modes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", required=True)
    parser.add_argument("--out", type=Path, default=Path("runtime/p1-ui"))
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work,
        browser(args.browser, Path(work) / "profile") as page,
    ):
            result = verify(page, args.out, args.port)
    (args.out / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
