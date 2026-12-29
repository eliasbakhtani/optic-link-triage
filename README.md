# optic-link-triage

When a 400G/800G link drops or runs high pre-FEC BER, the default reflex on the floor is to pull and RMA the optic. Half the time one dirty MPO lane is sitting 10 dB below its siblings and a ferrule clean fixes it in two minutes. This parses `ethtool -m`, Arista EOS DOM/counter tables, and `mlxlink` captures offline to separate single-lane MPO grime, uniform trunk attenuation, laser bias drift, and KP4 FEC cliff issues. Python 3.11+, stdlib only.

## Install

```sh
pip install -e .
```

To run straight from a checkout without installing:

```sh
PYTHONPATH=src python3 -m optic_link_triage --help
```

## Quick Start

Validate `profiles.toml` and record its SHA-256 digest:

```sh
optic-link-triage validate-profiles
```

Run the bundled 9-port rack queue (synthetic CLI captures, offline local evaluation; exit code `20` because two ports escalate):

```sh
optic-link-triage demo --format table
```

```text
optic-link-triage rack queue (ports=9 healthy=1 action=6 escalate=2 profiles=5d1d20ca5e27)
------------------------------------------------------------------------------------------------------------------------------
RANK   SCORE  STATUS          PORT                              PROFILE     ACTION                                  CONF  EXIT
------------------------------------------------------------------------------------------------------------------------------
   1   80.00  CRITICAL        port-04-prefec-ber-cliff-kp4      800G-DR8    ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS   0.93    10
   2   80.00  CRITICAL        port-06-eos-multilane-crc-flaps   800G-2xFR4  ISOLATE_LINK_AND_CAPTURE_FEC_COUNTERS   0.93    10
   3   71.25  CRITICAL        port-07-all-lane-los-trunk        800G-DR8    INSPECT_TRUNK_FIBER_OR_REMOTE_TX        0.92    10
   4   70.00  ESCALATE_HUMAN  port-08-multi-fault-conflict      800G-DR8    ESCALATE_MULTI_FAULT_CONFLICT           0.00    20
   5   65.00  ESCALATE_HUMAN  port-09-corrupt-eeprom            -           ESCALATE_INCOMPLETE_TELEMETRY           0.00    20
   6   60.00  CRITICAL        port-02-dirty-mpo-lane3-skew      800G-DR8    CLEAN_OR_REPLACE_MPO_PATCH_LANE         0.90    10
   7   60.00  CRITICAL        port-05-laser-bias-drift-sr8      800G-SR8    REPLACE_LOCAL_TRANSCEIVER               0.91    10
   8   27.50  WARN            port-03-trunk-attenuation-400g-dr4  400G-DR4    TEST_TRUNK_AND_PATCH_PANEL_LOSS         0.88    10
   9    0.00  PASS            port-01-healthy-800g-dr8          800G-DR8    NO_ACTION                               1.00     0
------------------------------------------------------------------------------------------------------------------------------
max_exit_code=20
```

Analyze a single capture with JSON or CSV output, explicit parser selection, counter/thermal baseline deltas, multi-port transcript extraction, or A/B swap-isolation RMA gating:

```sh
optic-link-triage analyze path/to/port.txt --parser auto --format json
optic-link-triage analyze fixtures/switch_ber/port-prbs31-glued-sync-loss.txt --format table
optic-link-triage analyze fixtures/switch_ber/port-multisample-marginal-spike.txt --format table
optic-link-triage analyze path/to/eos_port.txt --parser eos --baseline path/to/baseline.json
optic-link-triage queue path/to/rack_dir --format csv
optic-link-triage extract fixtures/switch_ber/switch-raw-multiport-ret7.txt --all-failing --format table
optic-link-triage extract fixtures/switch_ber/switch-raw-multiport-ret7.txt --port 12 --neighbor-context --format table
optic-link-triage extract fixtures/switch_ber/switch-raw-multiport-ret7.txt --serial UNKNOWN123 --format json
optic-link-triage isolate fixtures/isolation/case-module-follows-rma.json --format table
```

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Healthy (`PASS`) or valid `profiles.toml` |
| `10` | Single unambiguous fault action (`WARN` or `CRITICAL`) |
| `20` | Escalate (`ESCALATE_INCOMPLETE_TELEMETRY` or `ESCALATE_MULTI_FAULT_CONFLICT`) |
| `2` | Invalid CLI arguments, missing path, or invalid `profiles.toml` |

## Supported Formats & Profiles

Parsers (auto-detected or passed via `--parser`):

- **`ethtool`**: Linux `ethtool -m` output for 4-lane SFF-8636 and 8-lane CMIS modules, including optional module-embedded DOM threshold overrides and alarm flags.
- **`eos`**: Arista EOS `show interfaces transceiver dom` tables paired with optional `show interfaces counters errors` output (comma-delimited counters and `--baseline` delta support).
- **`mlxlink`**: Key-value link diagnostics (`State`, `Width`, `FEC`, `Temperature`, `Voltage` in V or mV, optional `Module Serial Number` / `PF Index` for dual-PF shared DOM inheritance, comma-separated or per-lane bias/Tx/Rx, `Raw Physical BER`, `Effective Physical BER`, `Effective Physical Errors`). Display floor sentinels (`<= 1e-200`) in `Raw Physical BER` are excluded with a warning rather than treated as healthy zero BER.
- **`switch_ber`**: Switch console per-lane BER and PRBS31 diagnostic logs (`fppN[0..7]` BER dumps and pipe-delimited PRBS31 + `SFP test all` tables). Automatically repairs glued `||` console rows, selects the final `SFP test all` pass, tracks multi-sample BER series (gating on peak BER while recording `ber_sample_count`, `peak_sample_index`, `latest_pre_fec_ber`, and `ber_transient_spike`), detects degraded EEPROM reads (`ret=7`, `-`, `N/A`), disables optical DOM alarms on passive copper (`CR4`/`CR8`/`DAC`), and invalidates printed `0.0` BER whenever a lane reports `LINK_DOWN`/`NO_SYNC`/`UNLOCKED`/`LOSS_OF_SYNC`.

Multi-port switch transcript extraction (`extract` subcommand):

- Parses raw multi-port switch console transcripts containing status rows (`fppN(...)`), multi-sample per-port BER dumps, and repeated `SFP test all` / `Port N:` EEPROM tables (always using the final `SFP test all` pass).
- Supports targeting by `--port N`, `--serial SN`, or `--all-failing`, plus optional `--neighbor-context` (`P-1, P, P+1` EEPROM neighbors) and `--unit Uxx` indexing.
- Degraded-EEPROM fallback: when `--serial SN` is not found in the transcript, returns a structured fallback listing every failing/marginal port whose EEPROM serial was unreadable (`ret=7` / `-` / `N/A`), indexed by `(unit, port)` with peak BER, sample index/count, and `eeprom_read_error` — never attaching the searched serial onto an unreadable port.

Physical A/B swap-isolation (`isolate` subcommand):

- Evaluates a JSON case tracking `t0` -> `t1` (clean/reseat) -> `control` (known-good Y on port B) -> `t2a` (Y on A) + `t2b` (X on B).
- Fail-closed RMA gating: `cold_idle` never qualifies a passing retest or control, load states and `(module_sn, port)` roles must match across stages, and incomplete or ambiguous swaps return `INDETERMINATE_NEEDS_PHYSICAL_STEP` (exit `20`) with an explicit `next_physical_step`.

Profiles declared in `profiles.toml` (`schema_version = 1`, validated with strict allowlists, no bool-as-int acceptance, finite floats only, SHA-256 recorded in every verdict):

- `400G-DR4` (4 lanes, 1310 nm SMF, `eml`, bank size 4)
- `800G-DR8` (8 lanes, 1310 nm SMF, `eml`, bank size 8)
- `400G-SR4` (4 lanes, 850 nm MMF, `vcsel`, bank size 4)
- `800G-SR8` (8 lanes, 850 nm MMF, `vcsel`, bank size 8)
- `800G-2xFR4` (8 lanes, 1310 nm CWDM SMF, `eml`, two independent 4-lane banks)

Module-embedded DOM thresholds override profile defaults when all four corners (`low_alarm < low_warn < high_warn < high_alarm`) are present.

## Physics & Evaluation Notes

- **LOS normalization**: `-40.0 dBm` (and `<= -39.9 dBm`), `-inf`, `LOS`, and `0.0000 mW` normalize to `(-40.0, is_los=True)`. `0.0 dBm` (`1.0 mW`) remains nominal optical power.
- **Effective BER sentinel**: Very small zero-error sentinels (`<= 1e-200`, such as `15E-255` in `mlxlink` output) normalize to `0.0` instead of failing validation.
- **Independent CWDM banks**: `800G-2xFR4` splits lanes `1-4` and `5-8` into separate skew banks so benign power offsets between independent CWDM wavelengths do not trigger false MPO skew faults.
- **Laser bias separation**: VCSEL multimode modules (`400G-SR4`/`800G-SR8`) and EML single-mode modules (`400G-DR4`/`800G-DR8`/`800G-2xFR4`) carry distinct bias bands (`15-18 mA` vs `110-125 mA` high warn/alarm).
- **KP4 RS-FEC(544,514)**: `rs544_cw_fail_prob(ber)` evaluates the i.i.d. binomial tail `P(K > 15)` for 10-bit symbols in log space (`8.152e-13` at the `2.4e-4` cliff). Real PAM4 receivers with 1-tap DFE produce burst errors, so empirical post-FEC frame error rates can exceed the i.i.d. curve by orders of magnitude at the same pre-FEC BER.
- **Fail-closed conflict resolution**: Every detector runs on every valid port. Reinforcing matches in the same `(fault_group, action)` merge; distinct fault groups or incompatible actions emit `ESCALATE_MULTI_FAULT_CONFLICT` with `confidence=0.0` and exit code `20`.
- **Priority queue score**: `S = min(100, base + fec_penalty + los_or_down_penalty + flap_penalty + blast_radius_bonus + escalation_bonus)`, ordered by `(-score, -is_link_down, -uncorrectable_delta, link_id)`.

## Known limitations

- Offline file parser only — no live SSH/switch collection or live CMIS Page 11h latch reads.
- `800G-2xFR4` bank checks evaluate each 4-lane bank independently; cross-bank offset flagging between the two duplex trunks is not implemented yet.

## Development

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
ruff check src tests
```
