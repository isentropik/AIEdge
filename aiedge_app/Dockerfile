FROM python:3.14.8-slim-trixie@sha256:89fb7d3da20043c370643435258bdd7ab755d326d359001d02988ed15ae5219e AS native-build
RUN apt-get update && apt-get install -y --no-install-recommends g++ && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY native.cpp checkpoint_native.cpp accounting_native.cpp package_assets.py check_accounting_core.py test_accounting_core.cpp check_native_preparation.py test_native_masked.cpp ./
COPY assets ./assets
RUN python package_assets.py && python check_accounting_core.py && python check_native_preparation.py && g++ -std=c++17 -O2 -ffp-contract=off -fPIC -shared -Iassets/include native.cpp -o libaiedge_native.so && g++ -std=c++17 -O2 -ffp-contract=off -fPIC -shared -Iassets/include accounting_native.cpp -o libaiedge_accounting.so && g++ -std=c++17 -O2 -ffp-contract=off -fPIC -shared -Iassets/include checkpoint_native.cpp -o libaiedge_accounting_checkpoint.so

FROM python:3.14.8-slim-trixie@sha256:89fb7d3da20043c370643435258bdd7ab755d326d359001d02988ed15ae5219e
ARG BUILD_VERSION
ARG BUILD_ARCH
LABEL io.hass.type="app" io.hass.version="${BUILD_VERSION}" io.hass.arch="${BUILD_ARCH}"
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 libgomp1 tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/aiedge
COPY requirements-linux-amd64.lock verify_notices.py ./
COPY third-party ./third-party
RUN python verify_notices.py
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements-linux-amd64.lock && pip check
COPY --from=native-build /build/libaiedge_native.so /build/libaiedge_accounting.so /build/libaiedge_accounting_checkpoint.so ./
COPY assets ./assets
COPY config.yaml ./
COPY hot_backup.py ./
COPY camera_control_snapshot.py camera_auto.py auto_capture.py auto_preview.py ./
COPY retention_settings.py published_usage.py resumed_usage.py resumed_evidence.py photo_forward.py ha_gas_sensors.py nominal_daily.py nominal_motion.py optical_daily.py nominal_register.py tracked_gas.py absolute_motion.py photo_register.py dial_travel.py integration.js ./
COPY capture_trial.py capture-trial.js ./
COPY reconcile.py register_repair.py capture_context.py compact_capture.py original_dials.py original_meter.py register_replay.py ./
COPY trial_results.py image_retention.py retention_history.py gap_images.py daily_mqtt.py daily_records.py daily_range.py daily_constraints.py daily_empirical.py recovery_range.py reviewed_photo.py recent_usage.py ./
COPY observation_support.py wheel_capture_policy.py event_selection.py event_recognition.py event_selection_config.py event_observation_read.py selector_observation.py meter_identity.py ./
COPY event_mode.py ha_event_selection.py event-selection-ui.js ./
COPY image_edit.py image-editor.js ./
COPY meter_profile.py meter-profile.js ./
COPY notices.js ./
COPY gas_trend.py chart_coverage.py tracked_bounds.py chart_hours.py chart_gap_flow.py chart_gap_rates.py chart_gap_original.py register_chart.py chart_rate_photos.py optical_rate.py hourly_dial.py hourly_photo.py meter_history.py register_history.py register-history.js gas_periods.py gas-charts.js ./
COPY archive.py archive_copy.py archive.js camera_image.py camera-image.js camera_lighting.py camera-lighting.js camera_setup.py setup-flow.js parity.css service.py http_server.py durable_file.py diagnostics.py performance.py lifecycle.py options.py capture.py capture_recovery.py capture_clock.py camera_transport.py camera_status.py accounting_native.py consumption_checkpoint.py consumption.py temporal_reading.py recognition.py review_store.py reader.py reading_format.py reading_bounds.py mqtt_output.py overview_history.py mqtt_consumption.py segment_evidence.py observed_gas.py native.py calibration.py calibration_builder.py marker_suggestions.py setup_store.py saved_file.py editor-geometry.js reference-image.js setup.js reading-format.js dashboard.js capture-review.js app.css index.html favicon.svg package_assets.py verify_runtime.py ./
RUN python verify_runtime.py --library /opt/aiedge/libaiedge_native.so --accounting-library /opt/aiedge/libaiedge_accounting.so
ENV PYTHONUNBUFFERED=1
CMD ["python", "service.py", "--supervised-data", "--data", "/data", "--bind", "0.0.0.0", "--ingress", "--native-library", "/opt/aiedge/libaiedge_native.so", "--accounting-library", "/opt/aiedge/libaiedge_accounting.so", "--models", "/opt/aiedge/assets/models"]



