{{/*
Helm helper that emits a CronJob with:
  - the Neo4j connection env from neo4j-credentials
  - a /bin/sh trap-EXIT wrapper that pushes status to Uptime Kuma
    (matches the fontem-stats-sync-daily pattern: default-down,
    flip to up only on rc=0; pod death + active-deadline still emit
    a down ping via the EXIT trap)
  - an optional Kuma push URL from the etl-kuma-push-urls Secret,
    keyed by the job's `name`. Missing key → push is skipped silently
    so the ETL still runs even if the monitor hasn't been provisioned
    yet.

Usage:
  {{- include "edgar-gmr-etl.cronjob" (dict
        "name"     "etl-eu-sanctions"
        "schedule" "0 7 * * *"
        "module"   "src.etl.load_eu_sanctions"
        "args"     (list)
        "deadlineSeconds" 3600
        "startingDeadlineSeconds" 3600   (optional)
        "cpuRequest" "250m" "cpuLimit" "1"
        "memRequest" "512Mi" "memLimit" "2Gi"
        "extraEnv" (list)
        "Values"    .Values
        "Release"   .Release) -}}
*/}}
{{- define "edgar-gmr-etl.cronjob" -}}
apiVersion: batch/v1
kind: CronJob
metadata:
  name: {{ .name }}
  namespace: {{ .Release.Namespace }}
  labels:
    app: {{ .name }}
    component: etl
spec:
  # CronJobs run on schedule unless .Values.cronjobsSuspended is true.
  # Default false so dev/staging/dast keep running; prod sets it to
  # true during the empty-stores phase before the wipe-and-replay
  # cutover. (Inverted from cronjobsEnabled so the Go-template
  # `default` zero-value trap doesn't bite — `default true false`
  # returns true.)
  {{- /*
    A job can override the chart-wide switch with its own `suspend`: the
    search rank job runs in fontem-shared, where the loaders stay paused,
    because testing and staging search the index it ranks.
  */}}
  {{- if hasKey . "suspend" }}
  suspend: {{ .suspend }}
  {{- else }}
  suspend: {{ .Values.cronjobsSuspended | default false }}
  {{- end }}
  schedule: {{ .schedule | quote }}
  {{- /*
    Without a starting deadline the controller starts the latest missed
    run as soon as a suspended CronJob is resumed, however old the miss.
    On 2026-12-07 that started etl-base-pt and the cover job that must
    follow it at the same moment. A job that is one link in a timed chain
    sets it, so a run missed by more than that is skipped, not run late.
  */}}
  {{- with .startingDeadlineSeconds }}
  startingDeadlineSeconds: {{ . }}
  {{- end }}
  concurrencyPolicy: Forbid
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 3
  jobTemplate:
    spec:
      {{- /*
        This deadline is load-bearing twice over: Kubernetes kills the
        job here, and it is also handed to the run log below as
        RUN_DEADLINE_SECONDS so the reaper can tell a crashed run from
        a live one. Both read the same expression on purpose — if they
        drifted, the reaper would either close live runs or leave dead
        ones open.
      */}}
      activeDeadlineSeconds: {{ .deadlineSeconds | default 3600 }}
      backoffLimit: 1
      template:
        metadata:
          labels:
            app: {{ .name }}
            component: etl
          annotations:
            linkerd.io/inject: disabled
        spec:
          restartPolicy: Never
          imagePullSecrets:
            - name: regcred
          {{- /*
            Prod pins the ETL to the production nodes (nodeSelector) and
            has to tolerate the taint they carry, or the selected pod can
            never schedule. Both rendered here, once, for every CronJob:
            until 2026-10-10 neither was, the values claimed otherwise,
            and prod's ETL ran on whichever development node had room.
          */}}
          {{- /* A job may pick its own nodes (`nodeSelector`), e.g. the one
                 with room for a large scratch volume. */}}
          {{- with (.nodeSelector | default .Values.nodeSelector) }}
          nodeSelector:
            {{- toYaml . | nindent 12 }}
          {{- end }}
          {{- with .Values.tolerations }}
          tolerations:
            {{- toYaml . | nindent 12 }}
          {{- end }}
          containers:
            - name: etl
              {{- /* A job may run its own image (`version`) while the rest of
                     the chart stays on .Values.version. */}}
              image: contribute.void42.internal/fontem/fontem-api:{{ .version | default .Values.version }}
              imagePullPolicy: Always
              env:
                - name: NEO4J_URI
                  valueFrom:
                    secretKeyRef:
                      name: neo4j-credentials
                      key: NEO4J_URI
                - name: NEO4J_USER
                  valueFrom:
                    secretKeyRef:
                      name: neo4j-credentials
                      key: NEO4J_USER
                - name: NEO4J_PASSWORD
                  valueFrom:
                    secretKeyRef:
                      name: neo4j-credentials
                      key: NEO4J_PASSWORD
                # Event log target (Phase B onward — see
                # fontem-ontology/MIGRATION.md). Producers emit
                # into events.entity_events instead of writing
                # downstream stores directly.
                - name: EVENTS_DATABASE_URL
                  valueFrom:
                    secretKeyRef:
                      name: fontem-postgres-credentials
                      key: EVENTS_DATABASE_URL
                # CRONJOB_NAME + IMAGE_TAG drive the events.etl_run
                # row that fontem_events.RunLog writes around each
                # invocation. Replaces the previous Uptime-Kuma push
                # trap with proper structured data for the data-
                # quality dashboard.
                - name: CRONJOB_NAME
                  value: {{ .name | quote }}
                - name: IMAGE_TAG
                  value: {{ .version | default .Values.version | quote }}
                # Mirrors activeDeadlineSeconds above. RunLog stores it
                # on the row so fontem_events.reaper can close runs
                # whose pod was killed before __exit__ could: past
                # started_at + this, Kubernetes has already stopped the
                # pod, so a row still marked 'running' is provably dead
                # rather than merely stale.
                - name: RUN_DEADLINE_SECONDS
                  value: {{ .deadlineSeconds | default 3600 | quote }}
                {{- range .extraEnv }}
                - {{ toYaml . | nindent 18 | trim }}
                {{- end }}
              {{- if or .needsEdgarData .needsEdgarDataRW .needsEsefData .needsFirdsCache .scratchSize }}
              # edgar-data / esef-data PVCs are owned by the main fontem-api
              # chart (RO mount; API workers write). firds-cache is owned by
              # this ETL chart (RW mount; the FIRDS cronjob writes downloaded
              # DLTINS zips and reuses them on the next run — see
              # gitops/infra/shared.yaml for the PV/PVC definition).
              volumeMounts:
                {{- if .needsEdgarData }}
                - name: edgar-data
                  mountPath: /edgar-data
                  readOnly: true
                {{- end }}
                {{- if .needsEdgarDataRW }}
                # RW: the price-universe exporter writes
                # /edgar-data/prices/universe_graph.json for the
                # price fetcher to consume.
                - name: edgar-data
                  mountPath: /edgar-data
                {{- end }}
                {{- if .needsEsefData }}
                - name: esef-data
                  mountPath: /esef-data
                  readOnly: true
                {{- end }}
                {{- if .needsFirdsCache }}
                - name: firds-cache
                  mountPath: /var/cache/firds
                {{- end }}
                {{- if .scratchSize }}
                # Node-local scratch for a job that downloads and indexes
                # large files; gone with the pod.
                - name: scratch
                  mountPath: {{ .scratchPath | default "/var/tmp/scratch" }}
                {{- end }}
              {{- end }}
              resources:
                requests:
                  cpu: {{ .cpuRequest | default "250m" }}
                  memory: {{ .memRequest | default "512Mi" }}
                limits:
                  cpu: {{ .cpuLimit | default "1" }}
                  memory: {{ .memLimit | default "2Gi" }}
              # `_run_wrapper` invokes the loader's `main()` inside a
              # `fontem_events.RunLog` context, so every run lands a
              # row in `events.etl_run` (status='running' on entry,
              # 'success'|'failed' on clean exit). SIGKILL / OOM /
              # activeDeadlineSeconds leave the row at 'running' with
              # no process left to close it; the etl-run-reaper
              # CronJob rewrites those to 'crashed' once
              # RUN_DEADLINE_SECONDS has provably elapsed, so the
              # data-quality dashboard can flag the crash without
              # scraping pod logs. Replaces the previous Uptime-Kuma
              # shell trap — same purpose, structured data instead of
              # a status ping with a stringly-typed summary.
              command:
                - python
                - -m
                - src.etl._run_wrapper
                - {{ .module | quote }}
                {{- range .args }}
                - {{ . | quote }}
                {{- end }}
          {{- if or .needsEdgarData .needsEdgarDataRW .needsEsefData .needsFirdsCache .scratchSize }}
          volumes:
            {{- if or .needsEdgarData .needsEdgarDataRW }}
            - name: edgar-data
              persistentVolumeClaim:
                claimName: edgar-data
            {{- end }}
            {{- if .needsEsefData }}
            - name: esef-data
              persistentVolumeClaim:
                claimName: esef-data
            {{- end }}
            {{- if .needsFirdsCache }}
            - name: firds-cache
              persistentVolumeClaim:
                claimName: firds-cache
            {{- end }}
            {{- if .scratchSize }}
            - name: scratch
              emptyDir:
                sizeLimit: {{ .scratchSize }}
            {{- end }}
          {{- end }}
{{- end -}}

{{/*
STATS_DATABASE_URL for a job that reads or writes the stats store, as a
YAML list for `extraEnv` (`include ... | fromYamlArray`). The password
comes first: Kubernetes expands $(VAR) in declaration order.
*/}}
{{- define "edgar-gmr-etl.statsEnv" -}}
{{- $s := .Values.statsStore -}}
- name: STATS_POSTGRES_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ $s.secretName }}
      key: POSTGRES_PASSWORD
- name: STATS_DATABASE_URL
  value: "postgresql://{{ $s.user }}:$(STATS_POSTGRES_PASSWORD)@{{ $s.host }}:5432/{{ $s.database }}"
{{- end }}
