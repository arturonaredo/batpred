# Continuidad Predbat — CT150 (paseo-serve)

Fecha de la sesión: 2026-10-24 (hora local española)
Objetivo de esta sesión: **preparar un workspace reproducible, recuperar contexto y verificar que se puede continuar desde CT150**.
NO se migró Home Assistant a CT150. NO se desplegó ninguna versión nueva sobre la instalación existente.

---

## 1. Inventario del entorno (verificado, no supuesto)

| Elemento | Valor real | Cómo se verificó |
|---|---|---|
| Host | `paseo-serve` — Debian GNU/Linux 13 (trixie), kernel 7.0.14-20-pve, x86_64 | `uname -a`, `/etc/os-release` |
| Proxmox | CT **150** = `paseo-serve`, en el nodo `pvegmk` (192.168.31.102) | `pct list` vía SSH a `pvegmk` |
| Usuario | `root` (uid 0) | `id` |
| Workspace persistente | `/root/Documents/Repositories/batpred` | clonado aquí |
| Paseo | v0.12.0, daemon local en `~/.paseo`, home `/root/.paseo` | `paseo --version`, `paseo project ls` |
| Herdr | 0.9.5, servidor local en `/root/.config/herdr/herdr.sock`, sesión `w3` | `herdr status` |
| Git | 2.47.3; GitHub CLI autenticado como `arturonaredo` (scopes repo/read:org/workflow) | `git --version`, `gh auth status` |
| Python | 3.13.5 del sistema; `coverage/venv` creado con `python3 -m venv` + `requirements.txt` | `python3 --version` |
| CPU / RAM / disco | 4 vCPU / 8 GiB RAM / 99 GB disco (64 GB libres) | `nproc`, `free -h`, `df -h` |

Rutas relevantes en CT150:
- Código: `/root/Documents/Repositories/batpred`
- Tests: `/root/Documents/Repositories/batpred/coverage/` (se ejecutan desde aquí, como exige `AGENTS.md`)
- Logs de test: `/root/Documents/Repositories/batpred/coverage/logs/`
- Bundle de respaldo: `/root/Documents/Repositories/batpred-fork-branches-20261024.bundle`
- Proyecto Paseo: `prj_108305c88d41b361` (`batpred`)
- Workspace Paseo: `wks_17c74c3afbde3049` — "Predbat CT150 — combined joint+Deye+diagnostics"

Home Assistant (host externo, **no migrado**): `192.168.31.54`, puerto 22222, add-on `6adb4f0d_predbat`,
contenedor `app_6adb4f0d_predbat`, config persistente `/addon_configs/6adb4f0d_predbat`, `/config` dentro del contenedor.

---

## 2. Procedencia del código y estado Git

### 2.1 Contribuciones (estado real en GitHub, comprobado hoy)

Las tres contribuciones son **PRs del upstream** `springfall2008/batpred` con las ramas en el fork `arturonaredo/batpred`.

| # | Título upstream | Rama (fork) | Tip confirmado hoy | Estado PR |
|---|---|---|---|---|
| 5498 | feat: experimental native joint EV and home battery planning | `feat/joint-site-shadow` | `85ef1088cc6d78ec85da365b548655babff9d674` | open, `mergeable_state: dirty` |
| 5505 | Add shared Deye/Solarman template with observed service sequences | `feat/deye-solarman-template` | `e8ca5b616372d1256eed7a7461961dab2ce4fdd9` | open |
| 5486 | Add configurable whole-site import diagnostics (no enforcement) | `feat/workstream-6a0000-grid-import-limit` | `60a7b3a3ca41121cc09f4f63c3b9146afd010a0d` | open |

Los tres checkpoints coinciden **exactamente** con los indicados. Las ramas no han avanzado.
Las tres parten del mismo ancestro `9bbe3f75` (v9.4.0), por lo que son separables y se mantienen separadas.

Ramas locales en este workspace:
- `pr-5498-joint` → `85ef1088`
- `pr-5505-deye` → `e8ca5b61` (`e8ca5b61` = `e8ca5b616372d1256eed7a7461961dab2ce4fdd9`)
- `pr-5486-diag` → `60a7b3a3`
- `combined-rebuild-946` → rama de trabajo combinada (base `v9.4.6`)

### 2.2 Versión base

- Upstream tag `v9.4.6` = `cca8967f7ce0fe0e03422ac7213a9996463d0deb` — **coincide exactamente con la versión Predbat desplegada declarada**.
- `upstream/main` estaba en ese mismo commit al verificar.

### 2.3 Qué está RECONSTRUIDO (no recuperado exactamente)

El workspace del Mac `batpred-946-combined-20261024` **no es recuperable desde aquí**: no hay acceso SSH al Mac
(192.168.31.20 responde en :22 pero rechaza todas las claves disponibles: `id_ed25519`, `id_ed25519_lxc`, `id_ed25519_proxmox`).
No hay bundle local del Mac ni parche binario de los cambios staged.

Lo que sí se ha hecho es **reconstruir** la combinación desde cero en CT150:

- base `v9.4.6` (`cca8967f`)
- cherry-pick de los 3 PRs, cada uno conservado como bloque de commits separado:
  1. `cdc62833` + `ccc770e5`…`9b70788d` → diagnósticos de importación (PR #5486), 1 commit efectivo
  2. `ccc770e5`…`9b70788d` → Deye/Solarman (PR #5505), 20 commits
  3. `81f2a4d8`…`cf0150b2` → joint planning (PR #5498), 12 commits
- resultado: 31 commits sobre v9.4.6, `HEAD = cf0150b21eee065ac363a2b725c520ff2ca477a1`,
  árbol `4898d5568ebf338432f5d89d333cb7d9b7e41d5c`

> El marcador del build desplegado `main-cca8967f-tree-b6795e715393` **NO se ha reproducido** y no se afirma haberlo reproducido.
> El árbol local `4898d556…` difiere del árbol desplegado `b6795e71…` porque los ajustes de integración local
> que se describen abajo **no estaban publicados en ninguna rama**.

### 2.4 Ajustes de integración NO publicados (aplicados aquí)

El workspace del Mac tenía, sobre la combinación rebaseada, ajustes adicionales que nunca se subieron a la PR joint.
Se han **reconstruido** aquí, deducidos de la diferencia entre v9.4.6 y las ramas (que parten de v9.4.0) y del
comportamiento descrito:

1. **`fetch.py` — conservar `car_manual_soc_kwh()` de v9.4.6** junto con la lectura de SoC condicionada a la
   disponibilidad de joint. La rama joint leía `get_arg("car_charging_manual_soc_kwh…")` en crudo; se usa el helper
   de v9.4.6 que acota (clamp) al tamaño de batería y redondea a 3 decimales.
2. **`fetch.py` — `car_manual_soc_mirror()` no publica el provisional del coche 0 como SoC real** cuando lo gestiona
   la sesión recurrente de joint. Se añadió el parámetro `joint_managed_cars`; el llamador pasa `{0}` si
   `recurring_enabled(...)`. Sin esto, el provisional 0 del joint se escribía sobre el valor manual real del usuario.
3. **`fetch.py` — actualización de tamaño de batería desde Octopus**: la rama manual se ejecuta **sólo** si
   `car_charging_manual_soc[car_n]` es realmente verdadero. Antes, el `elif` caía también para el caso joint.
4. **Verificación de que el fetch no lee el SoC prematuramente ni convierte el provisional en SoC manual**:
   `car_manual_soc_track()` sólo toca coches con `car_charging_manual_soc[car_n]` verdadero;
   `joint_site_recurring.py` lee su propio SoC de la entidad configurada;
   `joint_site_native.py:271` lee `car_charging_soc[0]` **sólo** si `car_charging_manual_soc[0]` es verdadero.

Estos 4 ajustes son **reconstrucciones razonadas**, no una copia byte a byte del Mac. Ver *Bloqueos*.

---

## 3. Validaciones realizadas y pendientes

### Realizadas
- Entorno: usuario, rutas, versiones, Git, Python, Herdr, Paseo, Proxmox — verificado en vivo.
- GitHub: los 3 checkpoints coinciden exactamente; los 3 PRs siguen abiertos y con las mismas cabeceras.
- Upstream: `v9.4.6` = `cca8967f…` = versión desplegada declarada.
- Reconstrucción: 3 bloques de commits cherry-picked sobre v9.4.6; conflictos resueltos **conservando ambos lados**
  (los registros de tests y el código de joint/diagnósticos son aditivos, no excluyentes).
- `python3 -m py_compile` sobre todos los módulos de `apps/predbat/`: sin errores.
- Import real con el venv: `fetch`, `prediction`, `joint_site_recurring`, `joint_site_native` importan OK.
- Bundle de seguridad: `batpred-fork-branches-20261024.bundle` (34 MB) con las 3 ramas + v9.4.6 + la combinada.
- Home Assistant: verificado **sólo en lectura** vía MCP. La instalación sigue intacta:
  - add-on `6adb4f0d_predbat` → `installed_version 1.7.1`, `auto_update: false`, `in_progress: false`
  - `select.predbat_joint_battery_min_window_minutes` = **5** con opciones `["5","15","30","60"]` (coincide con la selección guardada)
  - `predbat.status` = `Demand`, `binary_sensor.predbat_demand` = `on`, `predbat.control_conflicts` = 0, `predbat.control_failures` = 0
  - entidades Deye/Solarman presentes (`sensor.predbat_deyesolarman_0_charge_limit` = 10)

- Suite completa `./run_all` con `PREDBAT_JOINT_TEMPLATE_REQUIRED=1`: **395/395 grupos PASSED, 0 FAILED**
  (log: `coverage/logs/run_all_final.log`). Coincide con los 394 grupos del estado del Mac más el grupo nuevo
  `car_manual_soc_joint`.
- Suite aleatoria (`--random-run` sobre `cases/random_scenarios.yaml`): **20/20 escenarios `[ok]`**
  (log: `coverage/logs/run_random.log`).
- `./run_pre_commit` (ruff, black, cspell, markdownlint, interrogate, hooks de yaml/json/json5): **todo Passed**
  (log: `coverage/logs/pre_commit_final.log`).
- Prueba de regresión propia `apps/predbat/tests/test_car_manual_soc_joint.py` (grupo `car_manual_soc_joint`):
  cubre los 3 ajustes de `fetch.py`. Se ha verificado que **detecta los bugs**: revirtiendo el guard del mirror
  falla J4; revirtiendo la rama del tamaño de batería falla J8. Verificado también que pasa con los ajustes puestos.
- `python3 -m py_compile` sobre todos los módulos de `apps/predbat/`: sin errores.
- Import real con el venv: `fetch`, `prediction`, `joint_site_recurring`, `joint_site_native` importan OK.

### Hallazgo: error preexistente en la instalación desplegada (NO causado por esta sesión)

Al verificar el estado en vivo de Home Assistant por MCP, `predbat.status` aparece a veces como
`Error: Exception raised 'float' object cannot be interpreted as an integer`, con esta traza:

```
File "/config/output.py", line 3365, in yesterday_reconstruct_car_slots
    for minute in range(start_minutes, end_minutes, PREDICT_STEP):
TypeError: 'float' object cannot be interpreted as an integer
```

Datos verificados:

- La función implicada (`output.py::yesterday_reconstruct_car_slots`) es **byte-idéntica** entre el
  upstream `v9.4.6` y la rama combinada de este workspace (sha256 de la función:
  `7815c8fbf43a5187f7cf019262e589351aa00086f854794a456671e85e677a7c` en ambos). El `range()` con
  `start_minutes`/`end_minutes` en float está presente en el **v9.4.6 tal cual**, sin tocar.
- **Es anterior a esta sesión**: el primer error en el historial es `2026-10-23T23:40:04Z`; el workspace
  de CT150 se creó a las `2026-10-24T00:17Z` (37 minutos después). Esta sesión no ha desplegado nada
  (de hecho no hay acceso SSH al host de HA desde CT150).
- La propia instalación lo publica como `v9.4.6 (main-cca8967f-tree-b6795e715393)`, lo que **confirma
  el marcador del build desplegado** declarado en el enunciado.
- Es **intermitente y se recupera solo**: el estado alterna Demand / Charging / Joint waiting / Hold
  charging y vuelve a Demand ~35 s después del error. `control_conflicts` = 0 y `control_failures` = 0,
  luego los permisos de carga y las guardas siguen intactos.

**No se ha corregido**: corregirlo exigiría tocar `output.py` y potencialmente desplegar, lo que queda
fuera del alcance de esta inicialización ("la instalación de Home Assistant debe permanecer intacta").
Queda como **pendiente** y **reproducible en local**: la rama `combined-rebuild-946` contiene el mismo
código, así que puede reproducirse y arreglarse aquí antes de cualquier despliegue futuro.

### Pendiente
- **Reproducir el build desplegado exactamente**: requiere los objetos Git y el parche binario de los cambios
  staged del Mac, o un archivo completo verificado de código y tests.
- Confirmar `days_previous: [15]` / `days_previous_auto: true` y la ventana de histórico en la instalación de HA
  (la API de lectura por MCP no expone esos campos de configuración).
- Contrastar los 4 ajustes de integración reconstruidos contra el workspace original del Mac, cuando haya acceso.

---

## 4. Contexto de continuidad (sin secretos)

- **Instalación de HA: no tocar.** Es un despliegue vivo y en producción con permisos de carga, guardas de
  disponibilidad y frescura de SoC intactos. No cambiar esos ajustes sin instrucción explícita.
- `household_fallback` puede ser una respuesta segura y legítima: **no forzarlo a `applied`**.
- Las copias de configuración del host de HA (`/share/predbat-946-20261024-01/`,
  `/share/predbat-history15-20261024-03/`) son **privadas**: no publicarlas ni volcar su contenido en logs.
- SCP al host de HA requiere `-O` (SFTP no disponible).
- La separación de las 3 contribuciones debe conservarse: cada PR sigue siendo rebaseable y auditable por separado.
- La PR joint se auditó y publicó limpia mediante un commit normal, sin mezclar las otras contribuciones ni
  reescribir historial. **No rehacer esa limpieza.**

Credenciales: no hay ninguna en este workspace que se pueda reutilizar para el Mac o para el host de HA.
GitHub CLI sí está autenticado (`arturonaredo`). El resto de accesos son bloqueos reales, no de política.

---

## 5. Bloqueos concretos y artefactos que faltan

### Bloqueo 1 — acceso al Mac (crítico para "recuperado exactamente")
- `ssh` a `192.168.31.20` (puerto 22 abierto) rechaza las 3 claves disponibles.
- No existe Tailscale en CT150 ni canal alterno configurado.
- **Falta**: autorización de la clave pública de CT150 en el Mac, o un canal alternativo (Paseo pairing hacia el Mac).
- **Efecto**: no se pueden extraer los commits locales rebaseados ni el parche binario de los cambios staged.
- **Acción requerida (usuario)**: en el Mac, añadir la pubkey de CT150 a `~/.ssh/authorized_keys`, o exportar a mano
  desde el workspace `batpred-946-combined-20261024`:
  ```bash
  # en el Mac
  cd ~/.../batpred-946-combined-20261024
  git bundle create mac-local-commits.bundle --all
  git diff --cached --binary > mac-staged.patch
  git diff --binary > mac-unstaged.patch
  ```
  El bundle **no** incluye los cambios staged: hacen falta los parches.

### Bloqueo 2 — acceso SSH al host de Home Assistant
- `ssh -p 22222 root@192.168.31.54` → `Permission denied (publickey)` con las 3 claves disponibles.
- Consecuencia: no se pueden leer `/share/predbat-946-20261024-01/`, ni `release.json`, ni el recibo de despliegue,
  ni el `apps.yaml` previo al cambio a 15 días. El estado de la instalación se ha verificado sólo por MCP (lectura).
- **Falta**: autorización de pubkey de CT150 en el host de HA, o copia de `release.json` + recibo de despliegue.
- **Nota**: los paquetes runtime existentes **no sustituyen** al repositorio completo con tests.

### Bloqueo 3 — bug preexistente de `output.py` (no bloqueante para esta sesión)
- `output.py::yesterday_reconstruct_car_slots` usa `range()` con extremos float. Heredado de v9.4.6.
- Reproducible y corregible en este workspace; **no corregido** porque no se despliega nada en esta fase.
- Riesgo: un ciclo de planificación puede fallar y dejar el plan desactualizado durante ~35 s.

### Artefactos que aún faltan
1. Objetos Git + parche binario de los cambios staged de `batpred-946-combined-20261024` (Mac).
2. `release.json` y recibo de despliegue de `/share/predbat-946-20261024-01/` (host de HA).
3. Copia del `apps.yaml` previo al cambio a 15 días (`/share/predbat-history15-20261024-03/`).
4. `days_previous` / `days_previous_auto` confirmados desde la configuración de la instalación (no expuestos por la
   API de lectura por MCP).

---

## 6. Clasificación explícita

| Elemento | Estado |
|---|---|
| Los 3 checkpoints de las ramas en GitHub | **Recuperado exactamente** (verificados byte a byte contra la API) |
| `v9.4.6` = `cca8967f…` = versión desplegada declarada | **Recuperado exactamente** (verificado contra el tag upstream) |
| Selección de ventana de batería = 5 min, opciones 5/15/30/60 | **Recuperado exactamente** (verificado en vivo vía MCP) |
| Add-on `6adb4f0d_predbat` v1.7.1 intacto | **Recuperado exactamente** (verificado en vivo vía MCP) |
| Combinación de las 3 contribuciones sobre v9.4.6 | **Reconstruido** (cherry-pick con conflictos resueltos, no copia del Mac) |
| Los 4 ajustes de integración en `fetch.py` | **Reconstruido** (deducido; no verificado contra el original del Mac) |
| Árbol desplegado `b6795e715393…` | **Pendiente** (no reproducido; no se afirma reproducción) |
| Marcador `main-cca8967f-tree-b6795e715393` | **Recuperado exactamente** (leído de la instalación en vivo vía MCP: `v9.4.6 (main-cca8967f-tree-b6795e715393)`) |
| Suite de tests completa (395 grupos) + pre-commit + aleatoria | **Recuperado exactamente** (verificado en CT150) |
| `test_car_manual_soc_joint` (prueba de regresión de los ajustes) | **Reconstruido** (nueva, valida los 3 ajustes) |
