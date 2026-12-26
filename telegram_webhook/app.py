import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3
from boto3.dynamodb.conditions import Key

# Initialize AWS clients
dynamodb = boto3.resource('dynamodb')
bedrock = boto3.client('bedrock-runtime')

# Environment variables
TABLE_NAME = os.environ.get('TABLE_NAME', 'ChaplinEvents')
table = dynamodb.Table(TABLE_NAME)
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID')
BEDROCK_MODEL_ID = os.environ.get('BEDROCK_MODEL_ID', 'us.amazon.nova-2-lite-v1:0')

LOCAL_TZ = ZoneInfo('America/Bogota')


def fetch_recent_items(days=7):
    """Fetch the last N days of raw litter box events from DynamoDB (handles pagination)."""
    cutoff_utc = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_timestamp = int(cutoff_utc.timestamp())

    items = []
    query_kwargs = {
        'KeyConditionExpression': (
            Key('pet_id').eq('chaplin') & Key('timestamp').gte(cutoff_timestamp)
        )
    }

    while True:
        response = table.query(**query_kwargs)
        items.extend(response.get('Items', []))
        last_key = response.get('LastEvaluatedKey')
        if not last_key:
            break
        query_kwargs['ExclusiveStartKey'] = last_key

    items.sort(key=lambda x: int(x.get('timestamp', 0)))
    return items


def format_history_and_metrics(items, days=7):
    """Format events in Colombia local time and precompute exact summary metrics."""
    now_local = datetime.now(LOCAL_TZ)
    today_str = now_local.strftime('%Y-%m-%d')

    formatted_history = []
    visits_today = 0
    urine_durations = []
    feces_durations = []
    last_cleaning_ts = None
    last_visit_ts = None

    for item in items:
        ts = int(item['timestamp'])
        dt_local = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(LOCAL_TZ)
        event_type = item.get('estimated_type', 'unknown')
        duration = int(item.get('duration_seconds', 0))

        entry = {
            'fecha_hora': dt_local.strftime('%Y-%m-%d %H:%M:%S'),
            'tipo': event_type,
        }
        if event_type != 'limpieza_arenero':
            entry['duracion_segundos'] = duration
            last_visit_ts = ts
            if dt_local.strftime('%Y-%m-%d') == today_str:
                visits_today += 1
            if event_type == 'urine':
                urine_durations.append(duration)
            elif event_type == 'feces':
                feces_durations.append(duration)
        else:
            last_cleaning_ts = ts

        formatted_history.append(entry)

    visits_since_cleaning = None
    hours_since_cleaning = None
    if last_cleaning_ts is not None:
        visits_since_cleaning = sum(
            1
            for item in items
            if item.get('estimated_type') != 'limpieza_arenero'
            and int(item['timestamp']) > last_cleaning_ts
        )
        hours_since_cleaning = round(
            (now_local.timestamp() - last_cleaning_ts) / 3600, 1
        )

    hours_since_last_visit = (
        round((now_local.timestamp() - last_visit_ts) / 3600, 1)
        if last_visit_ts is not None
        else None
    )

    total_visits = len(urine_durations) + len(feces_durations)
    metrics = {
        'hora_actual_colombia': now_local.strftime('%Y-%m-%d %H:%M:%S'),
        'ventana_dias': days,
        'visitas_hoy': visits_today,
        'total_visitas_ventana': total_visits,
        'total_orina': len(urine_durations),
        'total_popo': len(feces_durations),
        'promedio_visitas_por_dia': round(total_visits / days, 2) if days else 0,
        'duracion_promedio_orina_seg': (
            round(sum(urine_durations) / len(urine_durations), 1)
            if urine_durations
            else None
        ),
        'duracion_promedio_popo_seg': (
            round(sum(feces_durations) / len(feces_durations), 1)
            if feces_durations
            else None
        ),
        'horas_desde_ultima_visita': hours_since_last_visit,
        'visitas_desde_ultima_limpieza': visits_since_cleaning,
        'horas_desde_ultima_limpieza': hours_since_cleaning,
    }
    return formatted_history, metrics


def ask_bedrock(system_prompt, user_message):
    """Send the conversation to Amazon Bedrock using the standardized Converse API."""
    try:
        response = bedrock.converse(
            modelId=BEDROCK_MODEL_ID,
            system=[{'text': system_prompt}],
            messages=[
                {
                    'role': 'user',
                    'content': [{'text': user_message}],
                }
            ],
            inferenceConfig={
                'maxTokens': 512,
                'temperature': 0.3,
            },
        )

        content_blocks = response.get('output', {}).get('message', {}).get('content', [])
        text_parts = [block['text'] for block in content_blocks if 'text' in block]
        if text_parts:
            return '\n'.join(text_parts).strip()
        return 'Lo siento, el modelo no devolvió una respuesta válida.'

    except Exception as e:
        print(f'Error calling Bedrock ({BEDROCK_MODEL_ID}): {e}')
        return f'Error procesando con IA: {str(e)}'


def send_telegram_message(chat_id, text):
    """Send a text message back to the Telegram user, with plain-text fallback."""
    if not TELEGRAM_BOT_TOKEN:
        print('Missing TELEGRAM_BOT_TOKEN')
        return

    url = f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage'

    def _post(payload_dict):
        data = urllib.parse.urlencode(payload_dict).encode('utf-8')
        req = urllib.request.Request(url, data=data, method='POST')
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status

    try:
        _post({'chat_id': chat_id, 'text': text, 'parse_mode': 'Markdown'})
    except urllib.error.HTTPError as http_err:
        print(f'Telegram Markdown send failed ({http_err.code}), retrying as plain text')
        try:
            _post({'chat_id': chat_id, 'text': text})
        except Exception as fallback_err:
            print(f'Error sending plain-text message to Telegram: {fallback_err}')
    except Exception as e:
        print(f'Error sending to Telegram: {e}')


def lambda_handler(event, context):
    try:
        body = event.get('body')
        if not body:
            return {'statusCode': 200, 'body': 'OK'}

        try:
            update = json.loads(body) if isinstance(body, str) else body
        except Exception:
            return {'statusCode': 200, 'body': 'Invalid JSON'}

        message = update.get('message', {})
        text = message.get('text', '')
        chat_id = message.get('chat', {}).get('id')

        # Security: Only answer to the authorized owner
        if str(chat_id) != str(TELEGRAM_CHAT_ID):
            print(f'Unauthorized chat_id: {chat_id}')
            return {'statusCode': 200, 'body': 'Unauthorized Chat ID'}

        if not text:
            return {'statusCode': 200, 'body': 'No text'}

        # Detectar el comando de limpieza
        if text.strip().lower() == '/arena_limpia':
            try:
                current_timestamp = int(datetime.now(timezone.utc).timestamp())
                table.put_item(
                    Item={
                        'pet_id': 'chaplin',
                        'timestamp': current_timestamp,
                        'estimated_type': 'limpieza_arenero',
                    }
                )
                send_telegram_message(
                    chat_id,
                    '¡Recibido! He registrado que acabas de limpiar el arenero de Chaplin.',
                )
                return {'statusCode': 200, 'body': 'Clean event logged'}
            except Exception as e:
                print(f'Error logging clean event: {e}')
                send_telegram_message(
                    chat_id,
                    'Hubo un error al intentar guardar el registro de limpieza en la base de datos.',
                )
                return {'statusCode': 200, 'body': 'DynamoDB Error handled'}

        # --- Flujo normal de Chat con IA ---
        try:
            items = fetch_recent_items(days=7)
        except Exception as e:
            print(f'Error reading DynamoDB: {e}')
            items = []

        history, metrics = format_history_and_metrics(items, days=7)
        metrics_json = json.dumps(metrics, indent=2, ensure_ascii=False)
        history_json = json.dumps(history, indent=2, ensure_ascii=False)

        system_prompt = (
            'Eres el asistente inteligente de Santiago, experto en gatos, especializado en analizar '
            'la salud y el comportamiento del gato "Chaplin" basándote en los registros de su arenero inteligente.\n\n'
            f'Resumen precalculado (hora local de Colombia, America/Bogota):\n{metrics_json}\n\n'
            f'Registros detallados de los últimos 7 días (hora local de Colombia):\n{history_json}\n\n'
            'Reglas:\n'
            '1. Responde siempre en español y basándote ESTRICTAMENTE en estos datos.\n'
            '2. Usa el resumen precalculado para conteos y promedios exactos; si necesitas otro cálculo, hazlo con cuidado a partir de los registros.\n'
            '3. Sé conciso, claro y amigable. Usa emojis relevantes.\n'
            '4. Asume que "urine" es orina y "feces" es popó.\n'
            '5. Un evento de tipo "limpieza_arenero" significa que Santiago limpió el arenero en ese momento.'
        )

        ai_response = ask_bedrock(system_prompt, text)
        send_telegram_message(chat_id, ai_response)

        return {'statusCode': 200, 'body': 'OK'}

    except Exception as e:
        print(f'Webhook Error: {e}')
        return {'statusCode': 200, 'body': 'Handled internal error'}
