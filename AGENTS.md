# AGENTS.md — Chaplin Poop Manager

Instrucciones y contexto base del proyecto para agentes de Antigravity.

## Descripción del proyecto
Sistema IoT + Serverless para monitorear las visitas al arenero del gato **Chaplin**, registrar eventos en AWS DynamoDB, recibir alertas en Telegram y consultar estadísticas/salud mediante IA en Amazon Bedrock.

## Estructura del repositorio
- `poop_counter/sheet_conter_esp32/sheet_conter_esp32.ino`: Firmware C++ (Arduino/ESP32) que detecta presencia, calcula duración y envía eventos por HTTPS.
- `ingestion_function/app.py`: AWS Lambda (Python 3.12) para `POST /ingest` (guarda en DynamoDB y notifica a Telegram).
- `telegram_webhook/app.py`: AWS Lambda (Python 3.12) para `POST /telegram-webhook` (comandos como `/arena_limpia` y chat con Amazon Bedrock).
- `template.yaml`: Plantilla AWS SAM (DynamoDB `ChaplinEvents`, `ChaplinHttpApi`, Lambdas y políticas IAM).
- `deploy.sh`: Script de build y despliegue con AWS SAM y `aws-vault`.
- `docs/plan-mejoras.md`: Diagnóstico técnico y hoja de ruta priorizada de mejoras.

## Reglas y convenciones importantes
- **Secretos:** Nunca commitear `samconfig.toml`, `secrets.h` ni `.env` (están en `.gitignore`).
- **Zona horaria:** El usuario está en Colombia (`America/Bogota`, UTC-5). Almacenar timestamps en UTC (epoch segundos) y formatear en hora local al presentar datos al usuario o al LLM.
- **Idioma:** Respuestas al usuario, mensajes de Telegram y documentación en español.
- **Plan activo:** Consultar `docs/plan-mejoras.md` antes de proponer o implementar mejoras de firmware, backend, IA o hardware.
