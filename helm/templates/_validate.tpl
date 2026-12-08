{{/*
Chart-level invariants that must fail `helm template` rather than surface as a runtime mystery.

`Cluster` external traffic policy silently SNATs the client's source address. For a tool whose
primary discriminator is the observed source tuple (does the CGNAT mapping survive a pause? does the
source port change?), that is not a tuning choice — it is a broken measurement that still reports
"success". So it is refused at render time.
*/}}
{{- define "connectiondoctor.validate" -}}
{{- if not (has .Values.service.udp.exposure (list "hostNetwork" "loadBalancer")) -}}
{{- fail (printf "service.udp.exposure must be hostNetwork or loadBalancer, got %q" .Values.service.udp.exposure) -}}
{{- end -}}
{{- if ne .Values.service.udp.externalTrafficPolicy "Local" -}}
{{- fail (printf "service.udp.externalTrafficPolicy must be Local (got %q): Cluster policy SNATs the client tuple and invalidates source-pinning" .Values.service.udp.externalTrafficPolicy) -}}
{{- end -}}
{{- if and (eq .Values.service.udp.exposure "hostNetwork") (eq (int .Values.service.udp.port) 8080) -}}
{{- fail "service.udp.port must not collide with the HTTP port" -}}
{{- end -}}
{{- /*
image.failOnErr: a blank or floating tag is refused at render time when this is on. Without it, a
typo in the tag leaves the PREVIOUS pod serving and the rollout reports success -- the deploy looks
green and the build that was supposed to ship never ran. The CI passes an immutable sha tag; this
guard is for the manual `helm upgrade` that forgets to.
*/ -}}
{{- if .Values.image.failOnErr -}}
{{- if not (toString .Values.image.tag) -}}
{{- fail "image.failOnErr is true but image.tag is empty: a missing tag means a failed build silently keeps the old pod serving" -}}
{{- end -}}
{{- end -}}
{{- if lt (int .Values.service.udp.port) 1024 -}}
{{- fail (printf "service.udp.port %d is privileged: binding it needs net.ipv4.ip_unprivileged_port_start=0, which couples the measurement to the same node sysctl Traefik depends on — an ingress regression would then be indistinguishable from a measurement failure" .Values.service.udp.port) -}}
{{- end -}}
{{- end -}}
