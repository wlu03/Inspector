# Local benchmark results

On December 13, 2026, Inspector ran its keyless heuristic driver against the four bundled apps with a 45-action limit. These are development runs on macOS using headless Chrome, Electron, an Android emulator and an iOS simulator. No external model judged the results.

| Fixture | Matched / planted | Recall | Matched / reported | Precision | Reproduced | Screens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Web](../examples/sample-buggy-app/bugs.json) | 9 / 13 | 69% | 9 / 15 | 60% | 9 / 9 | 9 / 9 |
| [Electron](../examples/sample-buggy-electron/bugs.json) | 6 / 6 | 100% | 6 / 10 | 60% | 6 / 6 | 3 / 3 |
| [Android](../examples/sample-buggy-android-native/bugs.json) | 1 / 1 | 100% | 1 / 1 | 100% | 1 / 1 | 1 / 1 |
| [iOS](../examples/sample-buggy-ios/bugs.json) | 6 / 8 | 75% | 6 / 6 | 100% | 6 / 6 | 3 / 3 |

**All 22 matched findings reproduced on the unchanged builds.** None returned `verified`. The separate [Chrome regression test](../tests/test_browser_regression.py) replays the Settings form, removes the planted exception in a temporary copy and checks that the visible confirmation appears.

Only the Android fixture met every [benchmark threshold](../TESTING.md#four-surface-benchmark). Its single crash is a small sample. Both mobile sessions stopped at the crash, so later adversarial actions were skipped. Screen coverage counts expected destinations reached, even when some of their controls went untested.

## Remaining gaps

- **Web** missed the theme reset, empty checkout, missing Export button and wrong-row removal. The theme probe observed the selected value surviving a route change. The sample keeps `pendingTheme` in module scope. Review that fixture before treating its stated navigation failure as reproducible. The default explorer avoids order placement and removal. A missing control requires an expectation about the intended interface.
- **iOS** missed the segmented theme mismatch and the inactive Share button. The current accessibility tree presents the picker as a group. A share flow needs a check for the expected system sheet.
- **Precision** uses one-to-one matches with planted issues. The six additional web reports and four additional Electron reports include accessibility findings and companion console errors. They remain unmatched in the score. The benchmark does not assume every unmatched report is a real defect.

Reproduce the measurements with `python scripts/benchmark.py --surface all --replay`. The JSON reports include the session IDs and replay evidence. Use `--gate` for a nonzero exit on any missed threshold.
