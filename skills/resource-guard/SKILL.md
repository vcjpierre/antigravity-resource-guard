---
name: resource-guard
description: Supervisa temperatura, CPU, GPU, memoria y procesos pesados desde el panel lateral derecho; pausa tareas que superan umbrales seguros y encola nuevas tareas hasta recuperar un margen saludable.
---

# Resource Guard

Este skill controla el monitor lateral y el gestor de cola del plugin `resource-guard`.

## Cuándo usarlo

- El usuario pide ver el consumo de CPU, memoria, GPU, temperatura o procesos pesados en el panel derecho.
- Se van a ejecutar tareas pesadas (compilaciones, pruebas, scripts intensivos) y deben pausarse o encolarse automáticamente si superan los umbrales seguros.
- El usuario quiere ajustar los umbrales máximos o los márgenes saludables de recuperación.

## Flujo recomendado

1. Llama a `open_monitor` (sin argumentos) para abrir el panel en el lateral derecho (`aux_pane`).
2. Usa `get_resource_status` para consultar el estado actual (`healthy`, `elevated`, `throttled`), las métricas y la cola.
3. Usa `enqueue_task` para lanzar o encolar comandos pesados bajo supervisión automática.
4. Usa `manage_task` (`pause`, `resume`, `promote`, `cancel`, `remove`) para controlar tareas individuales y `configure_thresholds` para ajustar límites e histéresis.
