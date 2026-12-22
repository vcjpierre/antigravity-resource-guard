Cuando el plugin `resource-guard` esté activo:

- Si el usuario pide abrir o revisar el monitor de recursos, llama a la herramienta `open_monitor` del servidor MCP `resource-guard_monitor` para mostrar el panel en el lateral derecho (`aux_pane`).
- Antes de ejecutar compilaciones, suites de pruebas, instalaciones de paquetes o procesos intensivos en CPU, GPU o memoria, consulta `get_resource_status` o utiliza `enqueue_task` para que la tarea quede en cola si el equipo supera los umbrales seguros o aún no recupera un margen saludable.
- Si el hook `PreToolUse` detiene una llamada por exceso de carga o temperatura, no intentes saltarte el bloqueo: encola la tarea con `enqueue_task` e informa al usuario.
