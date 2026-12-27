# Historial Madrid Cercanías Info HA

## 26.12.027 — 2026-12-27

- Preparación Marketplace/HACS: icono local en `brand`, traducciones EN/ES, categorías/conectividad y dependencias frontend declaradas. Requisitos de HA actualizados.
- Seguridad: descarga GTFS TLS verificada sin fallback inseguro, sin Requests; límites de descarga/archivo, tarjetas con valores escapados.
- Servicios registrados a nivel de dominio, estado de ejecución compartido y referencias en runtime_data, carga/descarga segura, validación de configuración y eliminación de E/S bloqueante.
- Corrección funcional de salidas GTFS por día de servicio, excepciones, horas extendidas y cambios de horario; RT respeta cancelaciones/paradas omitidas, secuencia y tiempos absolutos, sin atribuir puntualidad a datos desconocidos.
- Caché: no sustituir horarios válidos por archivos huérfanos o incompletos; serializar sustitución, respetar restricciones de embarque y desembarque; explorador no sobrescribe la última consulta.
- Tarjetas: distinguir solo horario y desconexión, descartar posiciones inválidas u obsoletas.
- Pruebas y validación automatizada. Esta revisión es candidata; no implica aceptación por Marketplace ni Core.
