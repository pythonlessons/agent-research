"""Logs, warnings, stderr and error replies of the job API hold no job text, page text, token or key."""

import logging
import warnings

from api_support import TOKENS, api_config, auth
from conftest import ENV
from fake_provider import error_reply, reply, search_result, text

from agent_research import loop


def test_no_job_text_token_or_key_reaches_a_log_or_an_error_reply(make_api, job_data, caplog, capfd, monkeypatch):
    caplog.set_level(logging.DEBUG)
    markers = [
        "hidden-input",
        "hidden-rules",
        "hidden-answer",
        "hidden-page",
        "hidden-scope",
        "hidden-key",
        "hidden-field",
        "hidden-token",
        "hidden-crash",
        *TOKENS.values(),
        ENV["RESEARCH_API_KEY"],
    ]
    real = loop._read_output

    def read_output(blocks, schema):
        if schema is not None:
            raise RuntimeError("hidden-crash")
        return real(blocks, schema)

    monkeypatch.setattr(loop, "_read_output", read_output)
    page = search_result("s1", "https://example.com/a")
    page["content"][0]["title"] = "hidden-page"
    private = job_data | {"input": "hidden-input", "instructions": "hidden-rules", "scope": "hidden-scope"}
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        refused = error_reply(401, "authentication_error")
        api = make_api(reply(page, text("hidden-answer")), reply(text("hidden-answer")), refused, config=api_config(workers=1))
        first = api.submit(private, key="hidden-key")
        api.finished(first)
        api.finished(api.submit(private | {"output_schema": {"type": "string"}}, key="hidden-key-2"))
        api.finished(api.submit(private, key="hidden-key-3"))
        api.cancel(first)
        errors = [
            api.post(private | {"input": "hidden-input changed"}, key="hidden-key"),
            api.post(private | {"hidden-field": 1}),
            api.post(b'{"input": "hidden-input"'),
            api.post(private | {"model": "hidden-field"}),
            api.post(private | {"output_schema": {"hidden-field": 1}}),
            api.client.get("/v1/jobs/x", headers={"Authorization": "Bearer hidden-token"}),
            api.client.post("/v1/jobs", headers=auth(**{"Idempotency-Key": "hidden-key\t"}), json=private),
        ]
        api.close()
    assert [response.status_code for response in errors] == [409, 422, 422, 403, 422, 401, 422]
    seen = [caplog.text, "".join(capfd.readouterr()), *(str(warning.message) for warning in caught)]
    seen += [response.text for response in errors]
    assert [marker for marker in markers if any(marker in part for part in seen)] == []
    # The log did capture the jobs, so the check above is not empty.
    for line in (f"job {first} accepted: caller=alpha", f"job {first} started: caller=alpha", f"job {first} finished: caller=alpha"):
        assert line in caplog.text
    assert "crashed" not in caplog.text and "job failed with RuntimeError" in caplog.text
