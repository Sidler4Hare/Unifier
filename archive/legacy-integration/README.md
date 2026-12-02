# Archived M1-M3 Integration Tests

These four test modules predated the 2026-11-04 repository test safety rules (`docs/测试禁令与规范.md` §10):

- `test_env_integration.py`: M1 container lifecycle integration script
- `test_pkg_integration.py`: M2 container package integration script
- `test_desktop_integration.py`: M3 host-session GUI integration script
- `test_resources_integration.py`: M4 multi-container resource integration script

They call `isolated_service()` to create and remove real containers (and `test_desktop_integration.py` mounts host desktop sockets directly), so direct execution is forbidden under the zero-new-container and isolated-display policy.

Offline integration policy contracts remain active in `tests/test_integration_policy.py` and `tests/test_guarded_test.py`; supervised container/hardware checks live in `tools/offline_test_guard.py`, `tools/reuse_test_guard.py`, and `tools/hardware_test_guard.py`.
