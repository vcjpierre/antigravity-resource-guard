# Registro de cambios

Todos los cambios relevantes de **Resource Guard** se documentan en este archivo siguiendo versionado semántico (`SemVer`).

## [1.1.0] - 2026-12-22

### Añadido

- Detección automática y no bloqueante de nuevas versiones contra GitHub Releases (`server/update_checker.py`).
- Aviso discreto en el panel lateral cuando hay una actualización disponible, con botón para abrir el release y comando `git pull`.
- Botón manual **Comprobar actualizaciones** y versión actual visible en la pestaña **Umbrales**.
- Workflow de GitHub Actions (`.github/workflows/ci.yml`) para compilar la interfaz en Ubuntu y ejecutar las pruebas en Windows.
- Sección **Instalación mediante prompt**, **Actualizaciones** y capturas de demostración en el `README.md`.

### Corregido

- Conservación de la posición de scroll y del foco de formularios entre actualizaciones de telemetría.
- Transición correcta desde la tarjeta inicial de conexión al panel principal en `ensureShell`.

## [1.0.0] - 2026-12-22

### Añadido

- Lanzamiento inicial del plugin para Google Antigravity en el panel lateral derecho (`aux_pane`).
- Telemetría nativa de Windows (CPU, memoria RAM, GPU por motor/PID, temperatura multi-fuente y procesos pesados).
- Cola de tareas con histéresis de margen saludable y suspensión/reanudación mediante `NtSuspendProcess` / `NtResumeProcess`.
- Hook preventivo `PreToolUse` para detener llamadas pesadas cuando el sistema supera los umbrales seguros.
