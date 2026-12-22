# Resource Guard

Plugin open source para **Google Antigravity** que se integra en el panel lateral derecho (`aux_pane`) para supervisar en tiempo real **CPU, memoria RAM, GPU, temperatura y procesos pesados**, evitando sobrecargas mediante pausa automática de procesos y una cola de tareas con histéresis de margen saludable.

## Características principales

- **Panel lateral derecho (`Monitor de recursos`)**: interfaz compacta integrada en el `aux_pane` de Antigravity con tarjetas en vivo, gráficos sparkline y marcas visuales de umbral máximo y margen saludable.
- **Supervisión de hardware en Windows sin dependencias externas**: utiliza la biblioteca estándar de Python (`ctypes` + PDH / Win32 API) para leer CPU, rendimiento del procesador, RAM física, utilización de GPU por motor/PID, VRAM y procesos más pesados.
- **Detección multi-fuente de temperatura**: consulta por orden de disponibilidad los contadores `Thermal Zone Information` de PDH, el servidor HTTP/WMI de LibreHardwareMonitor o OpenHardwareMonitor, `nvidia-smi` y `MSAcpi_ThermalZoneTemperature`.
- **Pausa y cola automática con histéresis**:
  - Cuando cualquier métrica supera su **umbral máximo seguro**, Resource Guard suspende el árbol de procesos de las tareas gestionadas (`NtSuspendProcess`) y retiene las nuevas tareas en cola (`queued`).
  - Solo reanuda (`NtResumeProcess`) y despacha la siguiente tarea cuando todas las métricas activas vuelven de forma sostenida por debajo del **margen saludable**.
- **Protección preventiva del agente (`PreToolUse`)**: incluye un hook en [hooks.json](hooks.json) que intercepta `run_command`, `run_workflow` e `invoke_subagent` cuando el sistema supera los umbrales seguros, invitando al agente a encolar el comando con `enqueue_task` y mostrando los intentos detenidos en el panel para encolarlos con un clic.
- **Control manual de procesos**: permite pausar y reanudar procesos externos pesados desde el panel, manteniendo protegidos los procesos críticos de Windows y de Antigravity.

## Demostración visual

| Monitor y cola de tareas | Procesos pesados y protección | Umbrales y margen saludable |
| :---: | :---: | :---: |
| ![Monitor de recursos y cola de tareas](docs/demo-monitor.png) | ![Lista de procesos pesados y protegidos](docs/demo-processes.png) | ![Configuración de umbrales y margen saludable](docs/demo-thresholds.png) |
| Métricas en vivo con sparklines, aviso de margen ajustado y cola supervisada. | Procesos del sistema/IDE protegidos y control manual de pausa/reanudación. | Límites máximos, márgenes de recuperación con histéresis y bloqueo por hook. |

## Requisitos

- **Sistema operativo**: Windows 10 / Windows 11.
- **Python**: 3.10 o superior disponible en el `PATH` (`python`). No requiere paquetes `pip` externos para ejecutarse.
- **Node.js**: solo necesario si deseas modificar y recompilar la interfaz en `ui-src/`.
- **Temperatura (opcional)**: en equipos de escritorio donde Windows no expone zonas térmicas ACPI en modo usuario, puedes ejecutar [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) (con su servidor web local o proveedor WMI activo) para visualizar la temperatura exacta.

## Instalación mediante prompt

Si ya usas **Antigravity**, copia y pega este prompt en una nueva conversación para que el agente instale, verifique y deje listo el plugin automáticamente:

```text
Instala el plugin Resource Guard para Antigravity siguiendo estos pasos:
1. Comprueba que `git` y `python` (3.10+) estén disponibles en el sistema.
2. Clona el repositorio `https://github.com/vcjpierre/antigravity-resource-guard.git` en `$env:USERPROFILE\.gemini\config\plugins\resource-guard` (si la carpeta ya existe, haz `git pull` o pregúntame antes de sobrescribirla).
3. Verifica que existan `plugin.json`, `mcp_config.json`, `hooks.json` y `dist/panel.html` (si faltara `dist/panel.html`, compílalo desde `ui-src` con `npm install` y `npm run build`).
4. Ejecuta `python tests/test_resource_guard.py` dentro del directorio del plugin para comprobar que la telemetría, la cola de tareas y el hook `PreToolUse` funcionan correctamente.
5. Verifica en el inventario de plugins (`GetAllPlugins`) que `resource-guard` aparezca habilitado (`disabled: false`), recarga el servidor MCP `resource-guard_monitor` si el servidor de lenguaje está activo y muéstrame el enlace `[Resource Guard](customization://resource-guard)` junto con las instrucciones para abrir **Monitor de recursos** desde el botón `+` del panel lateral derecho.
```

## Instalación manual

Clona el repositorio directamente en el directorio global de plugins de Antigravity:

```powershell
git clone https://github.com/vcjpierre/antigravity-resource-guard.git "$env:USERPROFILE\.gemini\config\plugins\resource-guard"
```

> El archivo compilado `dist/panel.html` ya viene incluido en el repositorio, por lo que no necesitas ejecutar `npm install` ni compilar nada para empezar a usarlo.

Después de clonar:

1. Abre Antigravity (o recarga la interfaz / reinicia la aplicación si la caché visual aún no detecta la nueva carpeta).
2. Verifica en **Customizations / Plugins** que **Resource Guard** aparezca habilitado.
3. Haz clic en el botón **`+`** del panel lateral derecho y selecciona **Monitor de recursos**, o pídele al agente:
   > *"Abre el monitor de recursos en el panel derecho"*

## Actualizaciones

El plugin comprueba automáticamente una vez cada 24 horas si existe una nueva versión publicada en GitHub Releases (y también puedes comprobarlo manualmente desde la pestaña **Umbrales**). Cuando hay una versión nueva, el panel muestra un aviso con el enlace al release y el comando para actualizar.

Para actualizar manualmente sin perder tus umbrales ni tu cola (se guardan en `${PLUGIN_DATA}`):

```powershell
git -C "$env:USERPROFILE\.gemini\config\plugins\resource-guard" pull
```

- Si solo cambió la interfaz (`dist/panel.html`), cierra y vuelve a abrir la pestaña **Monitor de recursos**.
- Si cambió el servidor Python (`server/`), recarga el servidor MCP `resource-guard_monitor` o reinicia Antigravity.

También puedes pedirle a Antigravity que lo actualice con este prompt:

```text
Actualiza mi plugin Resource Guard en `$env:USERPROFILE\.gemini\config\plugins\resource-guard` ejecutando `git pull`, verificando las pruebas con `python tests/test_resource_guard.py` y recargando el servidor MCP `resource-guard_monitor`.
```

Consulta el historial completo en [CHANGELOG.md](CHANGELOG.md).

## Uso desde el panel derecho

- **Cabecera**: muestra el estado actual (`Margen saludable`, `Margen ajustado` o `Umbral superado · Pausando`), el interruptor `Guardia activa` / `Solo observar` y el botón de reanudación global cuando haya procesos pausados.
- **Cola**: formulario rápido para encolar comandos PowerShell con prioridad (`high`, `normal`, `low`), estado en tiempo real, pausas acumuladas, salida reciente y acciones (`Pausar`, `Reanudar`, `Priorizar`, `Cancelar`, `Quitar`).
- **Pesados**: lista de procesos ordenados por carga compuesta de CPU, GPU y RAM, con interruptor opcional para auto-pausar procesos externos no protegidos.
- **Umbrales**: ajuste en caliente de los límites máximos y márgenes saludables de CPU, memoria, GPU y temperatura, concurrencia máxima y activación del hook `PreToolUse`.
- **Eventos**: historial cronológico de bloqueos, pausas, recuperaciones y ejecuciones.

## Herramientas MCP incluidas

El servidor MCP `monitor` (registrado por Antigravity como `resource-guard_monitor`) expone al agente:

| Herramienta | Propósito |
| --- | --- |
| `open_monitor` | Abre la interfaz interactiva en el panel lateral derecho (`aux_pane`) o vista global. |
| `get_resource_status` | Devuelve métricas actuales, umbrales, procesos pesados y estado de la cola. |
| `enqueue_task` | Añade un comando a la cola supervisada o lo ejecuta si hay margen saludable. |
| `manage_task` | Permite pausar, reanudar, priorizar, cancelar o quitar una tarea gestionada. |
| `configure_thresholds` | Actualiza umbrales, márgenes saludables, concurrencia y políticas de pausa. |

## Cómo funciona la histéresis de recursos

Por defecto se aplican los siguientes valores (editables desde la pestaña **Umbrales**):

| Métrica | Umbral máximo (pausa / cola) | Margen saludable (reanuda) |
| --- | --- | --- |
| CPU | `80%` | `62%` |
| Memoria RAM | `85%` | `72%` |
| GPU | `85%` | `68%` |
| Temperatura | `82 °C` | `72 °C` |

1. Si una métrica supera su umbral máximo durante `2 s` (o alcanza un pico extremo ≥ `95%`), el estado pasa a `throttled`.
2. Las tareas en ejecución se suspenden y las nuevas solicitudes quedan en cola.
3. Cuando **todas** las métricas activas bajan al margen saludable y se mantienen ahí durante `4 s`, el estado vuelve a `healthy`, reanudando las tareas pausadas y despachando la cola por prioridad.

## Desarrollo y compilación de la interfaz

Si modificas los archivos TypeScript/CSS en `ui-src/`:

```powershell
cd ui-src
npm install
npm run build
```

Esto regenera `dist/panel.html` con `@modelcontextprotocol/ext-apps` y `esbuild` en un único documento autocontenido compatible con la CSP de MCP Apps.

Para ejecutar la suite de pruebas local:

```powershell
python tests/test_resource_guard.py
```

## Estructura del proyecto

```text
antigravity-resource-guard/
├── plugin.json                 # Manifiesto del plugin de Antigravity
├── mcp_config.json             # Configuración stdio del servidor MCP
├── hooks.json                  # Hook PreToolUse para proteger el sistema
├── assets/logo.svg             # Icono del plugin
├── dist/panel.html             # Interfaz única compilada para aux_pane
├── hooks/pre_tool_guard.py     # Guardia síncrona para run_command / subagentes
├── rules/AGENTS.md             # Regla de comportamiento para el agente
├── skills/resource-guard/      # Skill con el flujo de uso
├── server/
│   ├── telemetry.py            # Recolector de métricas Windows (PDH + Win32)
│   ├── governor.py             # Máquina de estados, cola y NtSuspendProcess
│   └── mcp_server.py           # Servidor MCP JSON-RPC 2.0 sin dependencias
├── ui-src/                     # Código fuente TypeScript/CSS del panel
└── tests/                      # Pruebas automáticas de extremo a extremo
```

## Limitaciones conocidas

- Implementado específicamente para Windows (`pdh.dll`, `kernel32.dll`, `ntdll.dll`).
- En equipos donde la BIOS/ACPI no expone sensores térmicos en modo usuario, la tarjeta de temperatura indicará `Sin sensor` salvo que se ejecute un proveedor como LibreHardwareMonitor.

## Licencia

Distribuido bajo licencia MIT. Consulta [LICENSE](LICENSE) para más detalles.
