# Plan de Mejoras y Diagnóstico — Chaplin Poop Manager

Este documento consolida la revisión técnica realizada sobre el repositorio (`ESP32` + `AWS SAM` + `DynamoDB` + `Telegram` + `Amazon Bedrock`) y sirve como hoja de ruta para continuar el desarrollo en entorno local.

---

## 1. Resumen de la arquitectura actual

- **Hardware (`poop_counter/sheet_conter_esp32/sheet_conter_esp32.ino`):** ESP32 con sensor ultrasónico HC-SR04 (pines `TRIG 17`, `ECHO 16`) y LEDs (`LED_PIN 2`, `CLEAN_LED_PIN 26`). Envía `POST /ingest` con `pet_id`, `duration_seconds` y `timestamp` (UTC vía NTP).
- **Ingesta (`ingestion_function/app.py`):** Lambda Python 3.12 detrás de `ChaplinHttpApi`. Valida `x-api-key`, clasifica el evento con umbral fijo (`< 60s` = `urine`, `>= 60s` = `feces`), guarda en DynamoDB (`ChaplinEvents`) y envía notificación a Telegram.
- **Bot conversacional (`telegram_webhook/app.py`):** Lambda Python 3.12 para webhook de Telegram. Soporta `/arena_limpia` (guarda `estimated_type: "limpieza_arenero"`) y consultas en lenguaje natural usando Amazon Bedrock (`anthropic.claude-3-haiku-20240307-v1:0`) con historial de los últimos 7 días (ajustado a UTC-5 / Colombia).
- **Infraestructura (`template.yaml` y `deploy.sh`):** AWS SAM con DynamoDB `PAY_PER_REQUEST`, despliegue vía `aws-vault exec gauge-life --no-session`.

---

## 2. Bugs y puntos críticos a corregir primero (Fase 1 — Software)

### 2.1 Firmware ESP32 (`poop_counter/sheet_conter_esp32/sheet_conter_esp32.ino`)
1. **Duración inflada por el debouncing (~10 s extra) y filtro de falsos positivos ineficaz:**
   - Actualmente `sampleInterval = 2000` ms y `MAX_MISSED_READINGS = 5`, por lo que `chaplinIsPresent` pasa a `false` 10 segundos *después* de que Chaplin sale.
   - `timeExited` se captura en ese momento (`durationSeconds = timeExited - timeEntered`), sumando ~10 s artificiales a cada visita y haciendo que un falso positivo de 1–2 s pase el filtro `if (durationSeconds > 10)`.
   - **Corrección:** Guardar `lastSeenTime = getCurrentTimestamp()` en cada lectura válida de presencia y calcular `durationSeconds = lastSeenTime - timeEntered` al confirmar la salida. Añadir también *debounce de entrada* (ej. exigir 2–3 lecturas consecutivas con presencia antes de abrir una visita).
2. **Timeout excesivo en `pulseIn` (línea 137):**
   - `pulseIn(ECHO_PIN, HIGH, 3000000UL)` bloquea el `loop()` hasta 3 segundos si se pierde un eco.
   - **Corrección:** Reducir el timeout a `25000UL`–`30000UL` (25–30 ms, suficiente para >4 metros) y tomar la **mediana de 3–5 lecturas** para filtrar ruido ultrasónico.
3. **Resiliencia WiFi y pérdida de eventos:**
   - Si WiFi cae tras `setup()`, `sendDataToAWS()` descarta el evento sin reconectar ni reintentar.
   - **Corrección:** Activar `WiFi.setAutoReconnect(true)`, verificar/reconectar en `loop()`, añadir reintentos con una pequeña cola local (RAM o LittleFS/NVS) y habilitar watchdog (`esp_task_wdt`).
4. **Reset diario en UTC y polling constante de reloj (líneas 119–126):**
   - `getLocalTime(&timeinfo)` se llama en cada iteración del `loop()` sin pausa, y `activationsUntilCleaning` se reinicia a las `23:59 UTC` (18:59 hora Colombia) sin relación con la limpieza real (`/arena_limpia`).
   - **Corrección:** Evitar llamar `getLocalTime()` en cada ciclo rápido y mover el conteo de visitas desde la última limpieza al backend (DynamoDB).

### 2.2 Backend Serverless (`template.yaml`, `ingestion_function/app.py`, `telegram_webhook/app.py`)
1. **Timeout insuficiente en `IngestionFunction` (`template.yaml`):**
   - Hereda `Globals.Function.Timeout: 5` mientras la llamada a Telegram usa `timeout=5`. En *cold start* + DynamoDB + Telegram puede agotarse el tiempo.
   - **Corrección:** Subir `Timeout` de `IngestionFunction` a `15` segundos.
2. **Fallos silenciosos de Markdown en Telegram (`telegram_webhook/app.py`):**
   - `send_telegram_message()` usa `parse_mode: 'Markdown'` (legacy). Si Claude incluye caracteres sin escapar como `_` (por ejemplo, `limpieza_arenero`), Telegram responde `400 Bad Request` y el usuario no recibe respuesta.
   - **Corrección:** Implementar *fallback* automático a texto plano si el envío con formato falla (o migrar a `HTML` escapando caracteres).
3. **Reintentos duplicados de Telegram ante errores `500`:**
   - Si `telegram_webhook` devuelve `500`, Telegram reintenta el mismo update repetidamente (riesgo de ejecuciones repetidas de Bedrock o registros duplicados).
   - **Corrección:** Manejar errores controlados, notificar al usuario si corresponde y responder `200 OK` a Telegram.
4. **Modernización de fechas y paginación:**
   - Reemplazar `datetime.utcnow()` (deprecado en Python 3.12) por `datetime.now(timezone.utc)` y usar `zoneinfo.ZoneInfo("America/Bogota")` en lugar de restar 5 horas manualmente.
   - Manejar `LastEvaluatedKey` al consultar DynamoDB si se amplía la ventana de consulta (>7 días).

---

## 3. Precisión de datos, IA y alertas proactivas (Fase 2 — Software)

1. **Contador de visitas desde la última limpieza en la notificación:**
   - Al registrar un evento en `ingestion_function/app.py`, consultar cuántas visitas han ocurrido desde el último registro `limpieza_arenero` y mostrarlo en el mensaje de Telegram (ej. *"Lleva 5 visitas desde la última limpieza hace 26 h"*).
2. **Etiquetado real mediante botones inline en Telegram (*Ground Truth*):**
   - Adjuntar `reply_markup` (`inline_keyboard`) a cada alerta: `[💧 Orina] [💩 Popó] [💧+💩 Ambos] [🧹 Fui yo limpiando] [❌ Falsa alarma]`.
   - Procesar `callback_query` en `telegram_webhook/app.py` para guardar `verified_type` en DynamoDB. Esto permite descartar falsos positivos al limpiar con la pala y calibrar el umbral real de Chaplin con datos etiquetados.
3. **Métricas precalculadas en Python para el asistente de IA:**
   - Antes de invocar Bedrock, calcular en Python estadísticas exactas (visitas hoy, visitas desde última limpieza, promedio diario 7/30 días, duración promedio por tipo, tiempo transcurrido desde la última visita) y pasarlas junto con los registros crudos para evitar errores aritméticos del LLM.
   - Evaluar actualizar el `model_id` en Bedrock a un modelo más reciente disponible en la región.
4. **Alertas proactivas de salud (EventBridge Scheduler + Lambda):**
   - Agregar chequeo periódico (ej. cada 2–4 horas) para alertar por anomalías críticas en gatos:
     - **Ausencia de visitas / orina > 24 h** (posible obstrucción urinaria o estreñimiento).
     - **Visitas repetitivas en poco tiempo** (ej. >= 3–4 entradas en 1 hora, posible cistitis / FLUTD).
5. **Contexto adicional para correlaciones (`poop_counter/README.md`):**
   - Añadir comandos rápidos en Telegram (`/comida`, `/agua`, `/nota ...`) para registrar alimentación e hidratación en la misma tabla y permitir correlaciones con digestión y salud.
6. **Hardening de seguridad (`template.yaml` y webhooks):**
   - Añadir `NoEcho: true` a `ChaplinApiKey` y `TelegramBotToken` (o migrarlos a SSM Parameter Store).
   - Validar el header `X-Telegram-Bot-Api-Secret-Token` en `telegram_webhook/app.py` al registrar el webhook con `secret_token`.
   - Eliminar CORS `AllowOrigins: ["*"]` en `ChaplinHttpApi` si no existe frontend web.
   - Opcional: restringir `bedrock:InvokeModel` al ARN del modelo y fijar Amazon Root CA 1 en el ESP32 en lugar de `client.setInsecure()`.

---

## 4. Mejoras de Hardware para máxima precisión (Fase 3 — Hardware)

1. **Problema del ultrasonido (40 kHz) con gatos:**
   - El HC-SR04 opera a **40 kHz**. Aunque los humanos no lo escuchamos (~20 kHz máx.), **los gatos escuchan hasta ~64 kHz**. Un pulso constante cada 2 s en el arenero puede resultar molesto para Chaplin o generar rechazo, además de sufrir absorción/dispersión por el pelaje.
2. **Alternativa intermedia (silenciosa):**
   - Reemplazar el HC-SR04 por un **sensor láser ToF infrarrojo (`VL53L0X` / `VL53L1X`)**: completamente silencioso y mucho más estable frente al pelaje.
3. **Alternativa ideal (salto de calidad veterinario):**
   - Base con **4 celdas de carga + módulo `HX711`** debajo del arenero:
     - Presencia 100 % confiable y silenciosa.
     - Registra el **peso corporal de Chaplin** en cada visita.
     - Mide el **delta de peso** antes y después de salir (ayuda a distinguir orina/heces, detectar pujos sin evacuación y detectar automáticamente cuándo se limpia o rellena la arena).
