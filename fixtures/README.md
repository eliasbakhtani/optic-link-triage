# Synthetic Rack Fixtures

All captures in `fixtures/rack/` are synthetic inputs modeling public CLI formats
(`ethtool -m`, Arista EOS DOM and error counters, and `mlxlink`-style key-value diagnostics).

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
