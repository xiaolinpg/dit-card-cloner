"""
Regression for the infinite loop in the unsealed confirmation dialog (v0.8.2).

Root cause: clicking "continue distribution" only put allow_unsealed into the
local body and then called startPhase2() recursively. The recursion rebuilt
the body, the flag was lost, the backend returned need_confirm again, the
dialog reopened, and the result was an infinite loop.

Fix: thread allowUnsealed through the recursion as a parameter, and raise an
error outright when a confirmation has been given yet another one is
demanded, so no further recursion can happen.
"""

import os


def _html():
    path = os.path.join(os.path.dirname(__file__), "..", "dit",
                        "templates", "index.html")
    return open(path, encoding="utf-8").read()


class TestUnsealedConfirmLoop:
    def test_signature_accepts_flag(self):
        html = _html()
        assert "async function startPhase2(slot, isResume, allowUnsealed)" in html

    def test_flag_added_to_request_body(self):
        html = _html()
        assert "if (allowUnsealed) body.allow_unsealed = true;" in html

    def test_recursive_call_passes_flag(self):
        html = _html()
        assert "return startPhase2(slot, isResume, true)" in html, \
            "the retry after confirming must pass allowUnsealed, or it loops forever"
        assert "return startPhase2(slot, isResume);" not in html, \
            "no recursion without the argument, which would drop the confirmation flag"

    def test_no_flag_on_local_body_only(self):
        html = _html()
        # Old form: mutate the local body only, then recurse
        assert "body.allow_unsealed = true;\n                        return startPhase2(slot, isResume);" not in html

    def test_second_confirm_is_an_error(self):
        html = _html()
        assert "Distribution already confirmed, but the server asks again" in html, \
            "a second need_confirm after confirming must raise an error, not reopen the dialog"

    def test_overlay_not_stacked(self):
        html = _html()
        assert "unsealed-confirm-overlay" in html
        assert "document.querySelectorAll('.unsealed-confirm-overlay')" in html