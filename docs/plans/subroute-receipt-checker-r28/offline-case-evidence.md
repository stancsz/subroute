# Offline receipt-check verification

- Case: `tests/test_experiment_receipt_check.py::test_receipt_check_keeps_http_client_for_multiple_dispatches`
- Command: `.venv/Scripts/python.exe -m pytest tests/test_experiment_receipt_check.py::test_receipt_check_keeps_http_client_for_multiple_dispatches -q`
- Result: exit 0, 1 passed in 0.87s.
- Isolation: the test replaces `httpx.Client` with an in-test client that returns local response fixtures. No provider request was made.
- Assertions: status is `pass`; two dispatches join to two results; both expected call IDs are returned.
- Independent Advisor QA: ACCEPT, request `resp_0a817be11a75ec1e016b0f1a56bf1487d1bd0a05b6d5c3b776`.
- Release state: branch `staging` and `origin/staging` both pointed to `fece98076ff7a4f6cdbac769650a6f3928113bfc` before this evidence-only commit. No tracked source changes were made for this verification.
- Scope: one existing offline test only. No live provider inference, deployment, or production changes.
