# Predbat continuity notes - CT150 (paseo-serve)

Session date: 2026-10-24 (Spanish local time)
Aim of this session: **prepare a reproducible workspace, recover the context and confirm the work can
continue from CT150**.
Home Assistant was **not** migrated to CT150. No new version was deployed over the existing install.

---

## 1. Environment inventory (verified, not assumed)

| Item | Actual value | How it was verified |
|---|---|---|
| Host | `paseo-serve` - Debian GNU/Linux 13 (trixie), kernel 7.0.14-20-pve, x86_64 | `uname -a`, `/etc/os-release` |
| Proxmox | LXC **150** = `paseo-serve`, on node `pvegmk` (192.168.31.102) | `pct list` over SSH to `pvegmk` |
| User | `root` (uid 0) | `id` |
| Persistent workspace | `/root/Documents/Repositories/batpred` | cloned here |
| Tests | `/root/Documents/Repositories/batpred/coverage/` (run from here, as `AGENTS.md` requires) | repository layout |
| Test logs | `/root/Documents/Repositories/batpred/coverage/logs/` | created by this session |
| Safety bundle | `/root/Documents/Repositories/batpred-fork-branches-20261024.bundle` | created by this session |
| Paseo | v0.12.0, local daemon in `~/.paseo`, home `/root/.paseo` | `paseo --version`, `paseo project ls` |
| Herdr | 0.9.5, local server on `/root/.config/herdr/herdr.sock`, session `w3` | `herdr status` |
| Git | 2.47.3; GitHub CLI authenticated as `arturonaredo` (repo, read:org, workflow scopes) | `git --version`, `gh auth status` |
| Python | system 3.13.5; `coverage/venv` built with `python3 -m venv` plus `requirements.txt` | `python3 --version` |
| CPU / RAM / disk | 4 vCPU / 8 GiB RAM / 99 GB disk (64 GB free) | `nproc`, `free -h`, `df -h` |

Home Assistant (external host, **not migrated**): `192.168.31.54`, port 22222, add-on `6adb4f0d_predbat`,
container `app_6adb4f0d_predbat`, persistent config `/addon_configs/6adb4f0d_predbat`, `/config` inside
the container.

---

## 2. Code provenance and Git state

### 2.1 Contributions (GitHub state as checked today)

The three contributions are **upstream pull requests** on `springfall2008/batpred`, with the branches
held in the fork `arturonaredo/batpred`.

| # | Upstream title | Branch (fork) | Tip confirmed today | PR state |
|---|---|---|---|---|
| 5498 | feat: experimental native joint EV and home battery planning | `feat/joint-site-shadow` | `85ef1088cc6d78ec85da365b548655babff9d674` | open, `mergeable_state: dirty` |
| 5505 | Add shared Deye/Solarman template with observed service sequences | `feat/deye-solarman-template` | `e8ca5b616372d1256eed7a7461961dab2ce4fdd9` | open |
| 5486 | Add configurable whole-site import diagnostics (no enforcement) | `feat/workstream-6a0000-grid-import-limit` | `60a7b3a3ca41121cc09f4f63c3b9146afd010a0d` | open |

All three checkpoints match the ones given **exactly**. None of the branches has moved on.
The three share the same ancestor `9bbe3f75` (v9.4.0), so they stay separate and auditable.

Local branches in this workspace:

- `pr-5498-joint` -> `85ef1088`
- `pr-5505-deye` -> `e8ca5b61` (full sha `e8ca5b616372d1256eed7a7461961dab2ce4fdd9`)
- `pr-5486-diag` -> `60a7b3a3`
- `combined-rebuild-946` -> the combined working branch, based on `v9.4.6`

### 2.2 Base version

- Upstream tag `v9.4.6` = `cca8967f7ce0fe0e03422ac7213a9996463d0deb` - **exactly** the declared deployed
  Predbat version.
- `upstream/main` was on that same commit when checked.

### 2.3 What is RECONSTRUCTED (not recovered exactly)

The Mac workspace `batpred-946-combined-20261024` **cannot be recovered from here**: there is no SSH
access to the Mac (192.168.31.20 answers on port 22 but rejects every key available:
`id_ed25519`, `id_ed25519_lxc`, `id_ed25519_proxmox`). No bundle from the Mac and no binary patch of
the staged changes exist here.

What was done instead is **reconstruct** the combination from scratch on CT150:

- base `v9.4.6` (`cca8967f`)
- the three pull requests cherry-picked, each kept as a separate block of commits:
  1. `cdc62833` -> import diagnostics (PR #5486), one effective commit
  2. `ccc770e5` .. `9b70788d` -> Deye/Solarman (PR #5505), 20 commits
  3. `81f2a4d8` .. `cf0150b2` -> joint planning (PR #5498), 12 commits
- result: 32 commits on top of v9.4.6, `HEAD = 3adfcbeb85d40798be9d6680821f5c7cc86b8a00`,
  tree `832016bc4e56b01ed457b6591dd8b6ba50ee9893`

> The deployed build marker `main-cca8967f-tree-b6795e715393` was **not** regenerated, and no claim is
> made that it was. The local tree differs from the deployed tree `b6795e71...` because the local
> integration adjustments described below **were never published on any branch**.

### 2.4 Integration adjustments that were never published

The Mac workspace carried, on top of the rebased combination, extra adjustments that were never pushed
to the joint pull request. They have been **reconstructed** here, deduced from the difference between
v9.4.6 and the branches (which fork from v9.4.0) and from the described behaviour:

1. **`fetch.py` - keep `car_manual_soc_kwh()` from v9.4.6** together with the SoC read that is
   conditional on joint availability. The joint branch read `get_arg("car_charging_manual_soc_kwh...")`
   raw; the v9.4.6 helper is used instead, which clamps to the car's battery size and rounds to three
   decimals.
2. **`fetch.py` - `car_manual_soc_mirror()` must not publish the joint session's provisional value for
   car 0 as the real manual SoC.** A `joint_managed_cars` parameter was added; the caller passes `{0}`
   when `recurring_enabled(...)` is true. Without this, the joint provisional 0 was written over the
   user's real manual value.
3. **`fetch.py` - battery size update from Octopus**: the manual branch now runs **only** when
   `car_charging_manual_soc[car_n]` is genuinely true. Previously the `elif` also caught the joint case.
4. **Check that the fetch neither reads the SoC prematurely nor turns the provisional into the manual
   SoC**: `car_manual_soc_track()` only touches cars whose `car_charging_manual_soc[car_n]` is true;
   `joint_site_recurring.py` reads its own SoC from the configured entity;
   `joint_site_native.py:271` reads `car_charging_soc[0]` **only** when `car_charging_manual_soc[0]` is
   true.

These four adjustments are **reasoned reconstructions**, not a byte-for-byte copy of the Mac. See
*Blockers*.

---

## 3. Validation done and still pending

### Done

- Environment: user, paths, versions, Git, Python, Herdr, Paseo, Proxmox - all checked live.
- GitHub: the three checkpoints match exactly; the three pull requests are still open with the same
  heads.
- Upstream: `v9.4.6` = `cca8967f...` = the declared deployed version.
- Reconstruction: three blocks of commits cherry-picked onto v9.4.6; conflicts resolved by **keeping
  both sides** (the test registries and the joint/diagnostics code are additive, not exclusive).
- `python3 -m py_compile` over every module in `apps/predbat/`: no errors.
- Real import with the venv: `fetch`, `prediction`, `joint_site_recurring`, `joint_site_native` import
  cleanly.
- Full suite `./run_all` with `PREDBAT_JOINT_TEMPLATE_REQUIRED=1`: **395/395 groups PASSED, 0 FAILED**
  (log: `coverage/logs/run_all_final.log`). That is the 394 groups of the declared Mac state plus the
  new `car_manual_soc_joint` group. The full evidence, including the per-log breakdown, is in
  `docs/ct150/VERIFICATION-20261024.md`.
- Random suite (`--random-run` over `cases/random_scenarios.yaml`): **20/20 scenarios `[ok]`**
  (log: `coverage/logs/run_random.log`).
- `./run_pre_commit` (ruff, black, cspell, markdownlint, interrogate, yaml/json/json5 hooks): **all
  Passed** (log: `coverage/logs/pre_commit_final.log`).
- Own regression test `apps/predbat/tests/test_car_manual_soc_joint.py` (group `car_manual_soc_joint`)
  covers the three `fetch.py` adjustments. It was checked that it **detects the bugs**: reverting the
  mirror guard fails J4, reverting the battery size branch fails J8. It was also checked that it passes
  with the adjustments in place.
- Safety bundle refreshed: `batpred-fork-branches-20261024.bundle` (34 MB) with the three branches,
  `v9.4.6` and the combined branch. `git bundle verify` reports a complete history.
- Home Assistant verified **read-only** through MCP. The install is intact:
    - add-on `6adb4f0d_predbat` -> `installed_version 1.7.1`, `auto_update: false`, `in_progress: false`
    - the install publishes itself as `v9.4.6 (main-cca8967f-tree-b6795e715393)`
    - `select.predbat_joint_battery_min_window_minutes` = **5**, options `["5","15","30","60"]`, which
    matches the saved selection
    - `predbat.control_conflicts` = 0 and `predbat.control_failures` = 0
    - Deye/Solarman entities present (`sensor.predbat_deyesolarman_0_charge_limit` = 10)

### Pending

- **Reproduce the deployed build exactly**: needs the Git objects and the binary patch of the staged
  changes from the Mac, or a complete verified archive of the code and the tests.
- Confirm `days_previous: [15]` / `days_previous_auto: true` and the history window on the install.
  The read API used through MCP does not expose those configuration fields.
- Contrast the four reconstructed integration adjustments against the original Mac workspace, once
  access exists.

---

## 4. Finding: pre-existing error on the deployed install (NOT caused by this session)

While checking the live Home Assistant state through MCP, `predbat.status` sometimes reads
`Error: Exception raised 'float' object cannot be interpreted as an integer`, with this traceback:

```text
File "/config/output.py", line 3365, in yesterday_reconstruct_car_slots
    for minute in range(start_minutes, end_minutes, PREDICT_STEP):
TypeError: 'float' object cannot be interpreted as an integer
```

Verified facts:

- The function involved (`output.py::yesterday_reconstruct_car_slots`) is **byte-identical** between
  upstream `v9.4.6` and the combined branch in this workspace (sha256 of the function:
  `7815c8fbf43a5187f7cf019262e589351aa00086f854794a456671e85e677a7c` in both). The `range()` over the
  float `start_minutes`/`end_minutes` is present in **v9.4.6 as it stands**, untouched.
- **It predates this session**: the first error in the history is `2026-10-23T23:40:04Z`, while the
  CT150 workspace was created at `2026-10-24T00:17Z`, 37 minutes later. This session deployed nothing;
  in fact there is no SSH access to the Home Assistant host from CT150 at all.
- The install publishes itself as `v9.4.6 (main-cca8967f-tree-b6795e715393)`, which **confirms the
  declared deployed build marker**.
- It is **intermittent and self-recovering**: the state moves between Demand / Charging / Joint waiting
  / Hold charging and returns to Demand about 35 seconds after the error. `control_conflicts` = 0 and
  `control_failures` = 0, so the charging permissions and the guards are still intact.

**Not fixed**: a fix would mean changing `output.py` and possibly deploying, which is outside the scope
of this initialisation ("the Home Assistant installation must remain intact"). It stays **pending** and
is **reproducible locally**: the `combined-rebuild-946` branch carries the same code, so it can be
reproduced and fixed here before any future deployment.

---

## 5. Continuity context (no secrets)

- **Do not touch the Home Assistant install.** It is a live production deployment with the charging
  permissions, the availability guards and the SoC freshness left intact. Do not change those without
  an explicit instruction.
- `household_fallback` can be a safe and legitimate answer: **do not force it to `applied`**.
- The configuration copies on the Home Assistant host (`/share/predbat-946-20261024-01/`,
  `/share/predbat-history15-20261024-03/`) are **private**: do not publish them or dump their content
  into logs.
- SCP to the Home Assistant host needs `-O`, because SFTP is not available there.
- Keep the three contributions separate: each pull request must stay rebasable and auditable on its own.
- The joint pull request was audited and published clean through an ordinary commit, without mixing in
  the other contributions and without rewriting history. **Do not redo that clean-up.**

Credentials: no credential in this workspace can be reused for the Mac or for the Home Assistant host.
The GitHub CLI is authenticated (`arturonaredo`). The remaining accesses are real blockers, not policy.

---

## 6. Concrete blockers and artefacts still missing

### Blocker 1 - access to the Mac (critical for "recovered exactly")

- `ssh` to `192.168.31.20` (port 22 open) rejects all three available keys.
- There is no Tailscale on CT150 and no alternative channel configured.
- **Missing**: authorisation of the CT150 public key on the Mac, or an alternative channel (Paseo
  pairing towards the Mac).
- **Effect**: the locally rebased commits and the binary patch of the staged changes cannot be
  extracted.
- **Action needed (owner)**: on the Mac, add the CT150 public key to `~/.ssh/authorized_keys`, or
  export by hand from the `batpred-946-combined-20261024` workspace:

  ```bash
  # on the Mac
  cd <path>/batpred-946-combined-20261024
  git bundle create mac-local-commits.bundle --all
  git diff --cached --binary > mac-staged.patch
  git diff --binary > mac-unstaged.patch
  ```

  The bundle does **not** include the staged changes, so the patches are needed too.

### Blocker 2 - SSH access to the Home Assistant host

- `ssh -p 22222 root@192.168.31.54` returns `Permission denied (publickey)` with all three available
  keys.
- Consequence: `/share/predbat-946-20261024-01/`, `release.json`, the deployment receipt and the
  `apps.yaml` from before the switch to 15 days cannot be read. The state of the install was verified
  through MCP (read-only) instead.
- **Missing**: authorisation of the CT150 public key on the Home Assistant host, or a copy of
  `release.json` plus the deployment receipt.
- **Note**: the existing runtime packages **do not** replace the full repository with its tests.

### Blocker 3 - pre-existing `output.py` float range bug (not blocking this session)

- `output.py::yesterday_reconstruct_car_slots` calls `range()` with float bounds. Inherited from
  v9.4.6.
- Reproducible and fixable in this workspace; **not fixed** because nothing is deployed in this phase.
- Risk: one planning cycle can fail and leave the plan stale for about 35 seconds.

### Artefacts still missing

1. Git objects plus the binary patch of the staged changes from `batpred-946-combined-20261024`
   (Mac).
2. `release.json` and the deployment receipt from `/share/predbat-946-20261024-01/` (Home Assistant
   host).
3. The `apps.yaml` copy from before the switch to 15 days (`/share/predbat-history15-20261024-03/`).
4. `days_previous` / `days_previous_auto` confirmed from the configuration of the install, which the
   read API used through MCP does not expose.

---

## 7. Explicit classification

| Item | Status |
|---|---|
| The three branch checkpoints on GitHub | **Recovered exactly** (checked byte for byte against the API) |
| `v9.4.6` = `cca8967f...` = the declared deployed version | **Recovered exactly** (checked against the upstream tag) |
| Deployed build marker `main-cca8967f-tree-b6795e715393` | **Recovered exactly** (read from the live install through MCP) |
| Battery window selection = 5 minutes, options 5/15/30/60 | **Recovered exactly** (checked live through MCP) |
| Add-on `6adb4f0d_predbat` v1.7.1 intact | **Recovered exactly** (checked live through MCP) |
| Combination of the three contributions onto v9.4.6 | **Reconstructed** (cherry-pick with conflicts resolved, not a copy of the Mac) |
| The four integration adjustments in `fetch.py` | **Reconstructed** (deduced; not checked against the original on the Mac) |
| Deployed tree `b6795e715393...` | **Pending** (not reproduced, and no claim of reproduction) |
| Full test suite (395 groups) plus pre-commit plus random suite | **Recovered exactly** (verified on CT150) |
| `test_car_manual_soc_joint` (regression test for the adjustments) | **Reconstructed** (new; it validates the three adjustments) |
