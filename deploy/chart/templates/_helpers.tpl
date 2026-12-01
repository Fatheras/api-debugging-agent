{{- define "api-debugger.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "api-debugger.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "api-debugger.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/name: {{ include "api-debugger.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "api-debugger.selectorLabels" -}}
app.kubernetes.io/name: {{ include "api-debugger.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "api-debugger.validateValues" -}}
{{- if ne .Values.app.exposureMode "private" -}}
{{- fail (printf "app.exposureMode must be 'private', got %q" .Values.app.exposureMode) -}}
{{- end -}}
{{- if not (or (eq .Values.agent.mode "stub") (eq .Values.agent.mode "live")) -}}
{{- fail (printf "agent.mode must be 'stub' or 'live', got %q" .Values.agent.mode) -}}
{{- end -}}
{{- if eq .Values.agent.mode "live" -}}
{{- $live := required "agent.live is required when agent.mode=live" .Values.agent.live -}}
{{- if or (not $live.modelId) (not $live.modelApiVersion) (not $live.probePricingRevision) -}}
{{- fail "agent.live.modelId, agent.live.modelApiVersion, and agent.live.probePricingRevision must be non-empty when agent.mode=live" -}}
{{- end -}}
{{- if or (le (int $live.maxModelTurns) 0) (le (int $live.maxToolCalls) 0) (le (int $live.maxTrials) 0) (le (int $live.maxLabHttpRequests) 0) -}}
{{- fail "agent.live maxModelTurns, maxToolCalls, maxTrials, and maxLabHttpRequests must be positive integers" -}}
{{- end -}}
{{- if or (le (int $live.maxRunTokens) 0) (le (int $live.maxModelOutputTokens) 0) (le (int $live.probeInputTokenAllowance) 0) -}}
{{- fail "agent.live token ceilings must be positive integers" -}}
{{- end -}}
{{- if gt (int $live.maxModelOutputTokens) (int $live.maxRunTokens) -}}
{{- fail "agent.live.maxModelOutputTokens cannot exceed agent.live.maxRunTokens" -}}
{{- end -}}
{{- if gt (add (int $live.probeInputTokenAllowance) (int $live.maxModelOutputTokens)) (int $live.maxRunTokens) -}}
{{- fail "agent.live per-request token allowance exceeds agent.live.maxRunTokens" -}}
{{- end -}}
{{- if or (lt (int $live.maxAttemptsPerRequest) 1) (gt (int $live.maxAttemptsPerRequest) 3) (gt (int $live.maxAttemptsPerRequest) (int $live.maxModelTurns)) -}}
{{- fail "agent.live.maxAttemptsPerRequest must be between 1 and 3 and <= maxModelTurns" -}}
{{- end -}}
{{- if or (le (float64 $live.maxActiveSeconds) 0.0) (le (float64 $live.probeRequestTimeoutSeconds) 0.0) (le (float64 $live.maxEstimatedRunCost) 0.0) (le (float64 $live.probeInputUsdPerMillion) 0.0) (le (float64 $live.probeOutputUsdPerMillion) 0.0) -}}
{{- fail "agent.live duration and USD rate/cost ceilings must be strictly positive" -}}
{{- end -}}
{{- end -}}
{{- if not (or (eq .Values.artifacts.backend "local") (eq .Values.artifacts.backend "gcs")) -}}
{{- fail (printf "artifacts.backend must be 'local' or 'gcs', got %q" .Values.artifacts.backend) -}}
{{- end -}}
{{- if eq .Values.artifacts.backend "gcs" -}}
{{- $bucket := required "artifacts.bucket is required when artifacts.backend=gcs" .Values.artifacts.bucket -}}
{{- if or (contains ".." $bucket) (not (regexMatch "^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$" $bucket)) -}}
{{- fail (printf "artifacts.bucket must be a valid GCS bucket name, got %q" $bucket) -}}
{{- end -}}
{{- end -}}
{{- if or (not .Values.cloud.projectId) (not .Values.cloud.region) (not .Values.cloud.vertexLocation) -}}
{{- fail "cloud.projectId, cloud.region, and cloud.vertexLocation must be non-empty" -}}
{{- end -}}
{{- if not (regexMatch "^[a-f0-9]{64}$" .Values.app.corpusSnapshotId) -}}
{{- fail (printf "app.corpusSnapshotId must be a 64-character lowercase hex digest, got %q" .Values.app.corpusSnapshotId) -}}
{{- end -}}
{{- if ne (int .Values.worker.replicas) 1 -}}
{{- fail (printf "worker.replicas must be 1 in release 1 (confirmed-stop single-worker contract), got %v" .Values.worker.replicas) -}}
{{- end -}}
{{- if ne .Values.api.service.type "ClusterIP" -}}
{{- fail (printf "api.service.type must be ClusterIP for the private operator demo, got %q" .Values.api.service.type) -}}
{{- end -}}
{{- if ne .Values.mcp.service.type "ClusterIP" -}}
{{- fail (printf "mcp.service.type must be ClusterIP for internal MCP access, got %q" .Values.mcp.service.type) -}}
{{- end -}}
{{- if eq .Values.secrets.runtimeDb.name .Values.secrets.ownerDb.name -}}
{{- fail "secrets.runtimeDb.name and secrets.ownerDb.name must be distinct Kubernetes Secrets" -}}
{{- end -}}
{{- if eq .Values.secrets.operatorAuth.name .Values.secrets.mcpAuth.name -}}
{{- fail "secrets.operatorAuth.name and secrets.mcpAuth.name must be distinct Kubernetes Secrets" -}}
{{- end -}}
{{- if not (regexMatch "^[a-z0-9-]+:[a-z0-9-]+:[a-z0-9-]+$" .Values.cloudSql.instanceConnectionName) -}}
{{- fail (printf "cloudSql.instanceConnectionName must match project:region:instance, got %q" .Values.cloudSql.instanceConnectionName) -}}
{{- end -}}
{{- end -}}

{{- define "api-debugger.image" -}}
{{- $repo := required "image.repository is required" .Values.image.repository -}}
{{- $digest := required "image.digest is required (sha256:...)" .Values.image.digest -}}
{{- if not (regexMatch "^sha256:[a-f0-9]{64}$" $digest) -}}
{{- fail (printf "image.digest must be a sha256 digest (sha256:<64 hex chars>), got %q" $digest) -}}
{{- end -}}
{{- printf "%s@%s" $repo $digest -}}
{{- end -}}

{{- define "api-debugger.cloudSqlProxyImage" -}}
{{- $repo := required "cloudSql.image.repository is required" .Values.cloudSql.image.repository -}}
{{- if .Values.cloudSql.image.digest -}}
{{- if not (regexMatch "^sha256:[a-f0-9]{64}$" .Values.cloudSql.image.digest) -}}
{{- fail (printf "cloudSql.image.digest must be sha256:<64 hex chars>, got %q" .Values.cloudSql.image.digest) -}}
{{- end -}}
{{- printf "%s@%s" $repo .Values.cloudSql.image.digest -}}
{{- else -}}
{{- $tag := required "cloudSql.image.tag or cloudSql.image.digest is required" .Values.cloudSql.image.tag -}}
{{- printf "%s:%s" $repo $tag -}}
{{- end -}}
{{- end -}}

{{- define "api-debugger.apiName" -}}
{{- printf "%s-api" (include "api-debugger.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "api-debugger.mcpName" -}}
{{- printf "%s-mcp" (include "api-debugger.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "api-debugger.workerName" -}}
{{- printf "%s-worker" (include "api-debugger.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "api-debugger.apiServiceAccountName" -}}
{{- default (printf "%s-api" (include "api-debugger.fullname" .)) .Values.serviceAccounts.api.name -}}
{{- end -}}

{{- define "api-debugger.mcpServiceAccountName" -}}
{{- default (printf "%s-mcp" (include "api-debugger.fullname" .)) .Values.serviceAccounts.mcp.name -}}
{{- end -}}

{{- define "api-debugger.workerServiceAccountName" -}}
{{- default (printf "%s-worker" (include "api-debugger.fullname" .)) .Values.serviceAccounts.worker.name -}}
{{- end -}}

{{- define "api-debugger.dbOperatorServiceAccountName" -}}
{{- default (printf "%s-db-operator" (include "api-debugger.fullname" .)) .Values.serviceAccounts.dbOperator.name -}}
{{- end -}}

{{- define "api-debugger.mcpServiceUrl" -}}
{{- printf "http://%s:%d/mcp" (include "api-debugger.mcpName" .) (int .Values.mcp.service.port) -}}
{{- end -}}

{{- define "api-debugger.mcpAllowedHosts" -}}
{{- $svc := include "api-debugger.mcpName" . -}}
{{- $port := int .Values.mcp.port -}}
{{- $fqdn := printf "%s.%s.svc.cluster.local" $svc .Release.Namespace -}}
{{- printf "[\"%s\",\"%s:%d\",\"%s\",\"%s:%d\",\"127.0.0.1\",\"127.0.0.1:*\",\"localhost\",\"localhost:*\"]" $svc $svc $port $fqdn $fqdn $port -}}
{{- end -}}

{{- define "api-debugger.mcpAllowedOrigins" -}}
{{- $svc := include "api-debugger.mcpName" . -}}
{{- $fqdn := printf "%s.%s.svc.cluster.local" $svc .Release.Namespace -}}
{{- printf "[\"http://%s:*\",\"http://%s:*\",\"http://127.0.0.1:*\",\"http://localhost:*\"]" $svc $fqdn -}}
{{- end -}}

{{- define "api-debugger.runtimeConfigMapName" -}}
{{- printf "%s-runtime-config" (include "api-debugger.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "api-debugger.appSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
capabilities:
  drop:
    - ALL
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "api-debugger.cloudSqlProxySidecar" -}}
- name: cloud-sql-proxy
  image: {{ include "api-debugger.cloudSqlProxyImage" . | quote }}
  imagePullPolicy: {{ .Values.cloudSql.image.pullPolicy }}
  restartPolicy: Always
  args:
    - "--private-ip"
    - "--address=127.0.0.1"
    - "--port={{ int .Values.cloudSql.proxyPort }}"
    - "--structured-logs"
    - "--health-check"
    - "--http-address=0.0.0.0"
    - "--http-port={{ int .Values.cloudSql.healthPort }}"
    - "--max-sigterm-delay={{ .Values.cloudSql.maxSigtermDelay }}"
    - {{ .Values.cloudSql.instanceConnectionName | quote }}
  ports:
    - name: proxy-health
      containerPort: {{ int .Values.cloudSql.healthPort }}
      protocol: TCP
  startupProbe:
    httpGet:
      path: /startup
      port: proxy-health
    periodSeconds: 2
    failureThreshold: 30
  readinessProbe:
    httpGet:
      path: /readiness
      port: proxy-health
    periodSeconds: 5
    failureThreshold: 6
  livenessProbe:
    httpGet:
      path: /liveness
      port: proxy-health
    periodSeconds: 10
    failureThreshold: 6
  securityContext:
    allowPrivilegeEscalation: false
    readOnlyRootFilesystem: true
    runAsNonRoot: true
    runAsUser: 65532
    runAsGroup: 65532
    capabilities:
      drop:
        - ALL
    seccompProfile:
      type: RuntimeDefault
  resources:
    {{- toYaml .Values.cloudSql.resources | nindent 4 }}
{{- end -}}
