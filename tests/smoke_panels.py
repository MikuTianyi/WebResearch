"""Offline browser validation for semantic panel extraction. Optional browser extra."""

import argparse

from playwright.sync_api import sync_playwright

from web_research.browser._native_worker import PANELS

FIXTURE = """
<main>
  <button role="tab" aria-controls="a">First</button>
  <button role="tab" aria-controls="b" onclick="window.clicked=true">Second</button>
  <section role="tabpanel" id="a">Visible example</section>
  <section role="tabpanel" hidden id="b">
    <pre>Alternate example</pre><script type="application/json">ignored metadata</script>
    <div hidden>internal</div><form>private field</form>
  </section>
  <div role="tablist"><button role="tab" aria-selected="true">A</button>
    <button role="tab">B</button></div>
  <div><div role="tabpanel">A text</div><div role="tabpanel" hidden>B text</div></div>
  <div class="choices">
    <input type="radio" id="x" name="choice" checked><label for="x">One</label>
    <input type="radio" id="y" name="choice"><label for="y">Two</label>
  </div>
  <div><pre>First command</pre><pre hidden>Another command</pre></div>
  <div hidden>unlinked</div>
  <form><button role="tab" aria-controls="s">Submit</button></form>
  <div role="tabpanel" id="s" hidden>private</div>
</main>
"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", choices=["chrome", "msedge", "chromium"])
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel=args.channel, chromium_sandbox=True)
        page = browser.new_page(offline=True)
        page.set_content(FIXTURE)
        panels = page.evaluate(PANELS)
        assert panels == [
            {"title": "Second", "text": "Alternate example"},
            {"title": "B", "text": "B text"},
            {"title": "Two", "text": "Another command"},
        ], panels
        assert not page.evaluate("window.clicked")
        browser.close()
    print("Semantic panels OK")


if __name__ == "__main__":
    main()
