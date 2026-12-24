# Coraza CRS Update Script

`update-crs.sh` regenerates the OWASP CRS `RuleSource` manifests and the
`RuleData` manifest under `rules/owasp-crs/`, and optionally updates
`rules/crs-setup/` and `rules/recommended-conf/`, from upstream source
repositories. Rule storage uses the operator's `waf.k8s.coraza.io` CRDs
(`RuleSource` for SecLang, `RuleData` for `@pmFromFile` data files) — not
ConfigMaps/Secrets.

## Usage

```sh
okd/gateway/components/coraza/update-crs.sh [--source wasm|crs|coraza] [--tag <tag>] [--commit <sha>] [--repo-url <url>]
```

### Options

| Flag               | Description                                                                                                                                                            |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--source wasm`    | _(default)_ Pull rules from [networking-incubator/coraza-proxy-wasm](https://github.com/networking-incubator/coraza-proxy-wasm) — pre-validated for Envoy WASM runtime |
| `--source crs`     | Pull rules from [coreruleset/coreruleset](https://github.com/coreruleset/coreruleset) — official upstream CRS releases                                                 |
| `--source coraza`  | Update `rules/recommended-conf/rulesource.yaml` only from [corazawaf/coraza](https://github.com/corazawaf/coraza)                                                      |
| `--tag <tag>`      | Checkout a specific release tag (e.g. `v4.26.0`). Defaults to the latest tag if omitted                                                                                |
| `--commit <sha>`   | Checkout a specific commit SHA instead of a tag                                                                                                                        |
| `--repo-url <url>` | Override the source repository URL                                                                                                                                     |

## Examples

```sh
# Latest release from coraza-proxy-wasm (default)
okd/gateway/components/coraza/update-crs.sh

# Official CRS release by tag
okd/gateway/components/coraza/update-crs.sh --source crs --tag v4.26.0

# Specific commit from coraza-proxy-wasm
okd/gateway/components/coraza/update-crs.sh --source wasm --commit abc1234

# Update recommended-conf only from a specific coraza release
okd/gateway/components/coraza/update-crs.sh --source coraza --tag v3.3.0
```

## What Gets Updated

| Source         | Files modified                                                                                                                 |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `wasm` / `crs` | `rules/owasp-crs/*/rulesource.yaml` + `kustomization.yaml`, `rules/owasp-crs/ruledata.yaml`, `rules/crs-setup/rulesource.yaml` |
| `coraza`       | `rules/recommended-conf/rulesource.yaml` only                                                                                  |

### Notes

- Existing per-rule directories under `rules/owasp-crs/` are **fully replaced** on each run.
- Response body inspection rules (`response-950` through `response-955`) are generated but commented out in `owasp-crs/kustomization.yaml` — response-body inspection is not supported by the Envoy WASM filter.
- If `prettier` is installed it will format all generated YAML files automatically.

## Regex Compatibility Fix

After generating the RuleSources, `update-crs.sh` runs `fix_crs_regexes.py`, which escapes bare `{` characters inside `@rx` regex operands.

envoy-coraza (coraza-rs) compiles every `@rx` operand with Rust's `regex` crate, which rejects a `{` that is not a valid counted repetition (`{n}`, `{n,}`, `{n,m}`) — for example the shellshock pattern `^\(\s*\)\s+{`. The operator's admission-time validation uses Go's `regexp`, which treats such a `{` as a literal. A RuleSource containing one of these patterns therefore passes admission but is then NACKed by Envoy over ECDS, leaving the WAF silently not inspecting traffic.

The fixer escapes only a bare `{` to `\{` (a literal `{` in every regex engine) and leaves untouched:

- braces that are already escaped (`\{`),
- braces inside a character class (`[...]`),
- valid counted repetitions (`{n}`, `{n,}`, `{n,m}`),
- braces inside `\x{..}` / `\p{..}` / `\P{..}` escapes.

The transform is idempotent and a no-op on patterns that are already valid, so it is safe to re-run on every regeneration and stays harmless once upstream CRS fixes a pattern.
