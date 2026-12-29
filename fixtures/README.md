# Synthetic Fixtures

All captures and isolation cases under `fixtures/` are synthetic inputs modeling public CLI formats
(`ethtool -m`, Arista EOS DOM/error counters, `mlxlink`, and switch console PRBS/BER tables).

## `fixtures/rack/`

| Fixture | Format | Profile | Scenario |
| --- | --- | --- | --- |
| `port-01-healthy-800g-dr8.txt` | `ethtool` | `800G-DR8` | Nominal DOM and FEC |
| `port-02-dirty-mpo-lane3-skew.txt` | `ethtool` | `800G-DR8` | Lane 3 Rx drop (`-13.40 dBm`), siblings nominal |
| `port-03-trunk-attenuation-400g-dr4.txt` | `ethtool` | `400G-DR4` | Uniform Rx attenuation (`-8.60..-9.10 dBm`) |
| `port-04-prefec-ber-cliff-kp4.txt` | `mlxlink` | `800G-DR8` | Raw BER `3.1E-4`, sentinel effective BER `15E-255`, 0 effective errors |
| `port-05-laser-bias-drift-sr8.txt` | `ethtool` | `800G-SR8` | VCSEL lane 5 high bias (`19.20 mA`) and low Tx (`-8.10 dBm`) |
| `port-06-eos-multilane-crc-flaps.txt` | `eos` | `800G-2xFR4` | Dual CWDM banks with nominal per-bank skew, FCS/symbol errors, 4 flaps |
| `port-07-all-lane-los-trunk.txt` | `ethtool` | `800G-DR8` | All 8 Rx lanes at `0.0000 mW / -inf dBm`, local Tx nominal |
| `port-08-multi-fault-conflict.txt` | `ethtool` | `800G-DR8` | Lane 2 Rx drop plus host Vcc low alarm (`2.98 V`) |
| `port-09-corrupt-eeprom.txt` | `ethtool` | `800G-DR8` | `NaN` temperature and truncated lane dump |

## `fixtures/switch_ber/`

| Fixture | Format | Scenario |
| --- | --- | --- |
| `port-prbs31-glued-sync-loss.txt` | `switch_ber` | Glued `||` PRBS31 rows, two `SFP test all` passes (last used), lane 1 `LINK_DOWN` printing `0.0` BER invalidated |
| `port-fpp-400g-cr8-high-ber.txt` | `switch_ber` | 8-lane passive copper (`400G-CR8`, `RS544-2xN`, `has_dom=False`) with lane 5 (`fpp19[4]`) at `3.2e-4` BER |
| `port-multisample-marginal-spike.txt` | `switch_ber` | 6 timestamped BER samples on `fpp12` (`800G-DR8`): lane 5 spikes to `5.05e-05` in sample 3/6 and drops to `1.96e-05` in sample 6 -> gated on peak with `ber_transient_spike=True` |
| `switch-raw-multiport-ret7.txt` | `switch_ber` transcript | Multi-port switch transcript (`fpp11`, `fpp12`, `fpp13`, `fpp24`) with two `SFP test all` passes (final pass used), degraded EEPROM `ret=7` + multi-sample BER spike on `fpp12`, and readable-serial marginal port `fpp24` |

## `fixtures/isolation/`

| Fixture | Verdict | Exit | Scenario |
| --- | --- | --- | --- |
| `case-module-follows-rma.json` | `FAULT_FOLLOWED_MODULE_RMA_OPTIC` | `10` | T0/T1 fail, control Y passes, Y on A passes, X on B fails -> RMA approved |
| `case-port-stays-no-rma.json` | `FAULT_STAYED_ON_PORT_OR_TRUNK` | `10` | T0/T1 fail, control Y passes, Y on A fails, X on B passes -> do not RMA optic |
| `case-incomplete-needs-control.json` | `INDETERMINATE_NEEDS_PHYSICAL_STEP` | `20` | T0/T1 fail, missing control and A/B swap captures -> gated on next physical step |
