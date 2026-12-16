#!/bin/sh
set -eu

GUNICORN_ACCESS_LOG_FORMAT='%(t)s "%(m)s %(U)s %(H)s" %(s)s %(b)s %(D)s request_id="%({x-request-id}o)s" correlation_id="%({x-correlation-id}o)s" auth=%({dtc.auth}e)s pcache=%({dtc.pcache}e)s status=%(s)s duration_ms=%(M)s route="%({dtc.route}e)s" authenticated=%({dtc.authenticated}e)s job_handler=%({dtc.job_handler}e)s ua=%({dtc.ua}e)s edge=%({dtc.edge}e)s qs=%({dtc.qs}e)s queue_ms=%({dtc.queue_ms}e)s inflight=%({dtc.inflight}e)s app_ms=%({dtc.app_ms}e)s cpu_ms=%({dtc.cpu_ms}e)s db_n=%({dtc.db_n}e)s db_ms=%({dtc.db_ms}e)s dbp_n=%({dtc.dbp_n}e)s dbp_ms=%({dtc.dbp_ms}e)s db_steps=%({dtc.db_steps}e)s cache_n=%({dtc.cache_n}e)s cache_ms=%({dtc.cache_ms}e)s gc_ms=%({dtc.gc_ms}e)s gc2_n=%({dtc.gc2_n}e)s render_ms=%({dtc.render_ms}e)s ext_n=%({dtc.ext_n}e)s ext_ms=%({dtc.ext_ms}e)s spc_hit=%({dtc.spc_hit}e)s spc_miss=%({dtc.spc_miss}e)s spc_bytes=%({dtc.spc_bytes}e)s view_ms=%({dtc.view_ms}e)s pre_cpu_ms=%({dtc.pre_cpu_ms}e)s view_cpu_ms=%({dtc.view_cpu_ms}e)s qk=%({dtc.qk}e)s vip=%({dtc.vip}e)s onboarding=%({dtc.onboarding}e)s'
# The format above already excludes the query string, the client address and every
# header. Relay's recipient links put an opaque per-recipient token in the path
# instead, so the logger class redacts that one segment before it is written.
GUNICORN_LOGGER_CLASS='core.gunicorn_logging.RecipientTokenSafeLogger'

case "${1:-web}" in
  web|web-migrate)
    # Coolify Compose has no separate release task. Apply this image's schema
    # before readiness can admit traffic or release the dependent worker.
    # Other deployment controllers continue to own their migration step.
    if [ "${1:-web}" = web-migrate ]; then
      python manage.py web_bootstrap --noinput || exit 21
      # Relay-owned schedules and mail templates are maintained out of band.
      # A transient Relay outage must not keep the web process from serving;
      # failures remain visible so an operator can retry the command.
      if [ "${RELAY_SYNC_SCHEDULES:-true}" != false ]; then
        if ! python manage.py sync_relay_schedules; then
          echo "Relay schedule sync failed; web startup continues; retry manage.py sync_relay_schedules after Relay recovers." >&2
        fi
      fi
      if ! python manage.py import_mail_templates; then
        echo "Relay mail-template import failed; web startup continues; retry manage.py import_mail_templates after Relay recovers." >&2
      fi
    fi
    exec gunicorn website.wsgi:application --config gunicorn.conf.py --bind 0.0.0.0:8000 --workers "${WEB_CONCURRENCY:-4}" --threads "${WEB_THREADS:-2}" --worker-class gthread --timeout 90 --access-logfile - --access-logformat "$GUNICORN_ACCESS_LOG_FORMAT" --logger-class "$GUNICORN_LOGGER_CLASS" --error-logfile -
    ;;
  staging-worker)
    exec python -m core.staging_worker_gate
    ;;
  worker)
    # The service selects its backend through DJANGO_SETTINGS_MODULE.
    # Coolify's worker profile executes domain jobs locally with the database
    # runner's leases and retries; Relay remains the email transport.
    # Bootstrap Django once; the persistent loop skips per-poll system checks.
    exec python manage.py jobs_worker
    ;;
  *)
    echo "Usage: entrypoint.sh [web|web-migrate|staging-worker|worker]" >&2
    exit 64
    ;;
esac
