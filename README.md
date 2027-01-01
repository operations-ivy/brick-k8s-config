# brick-k8s-config

Cluster-level infrastructure for the k3s cluster: Raspberry Pi 5s and an
amd64 desktop (`sprawl-control-1` the control plane since 2026-12-06, before it
`sprawl-worker-2`; `sprawl-worker-2`, `brick2000`, `sprawl-worker-1` and `sprawl-worker-3` workers).
Until 2026-12-28 they were brickronomicon, brick420, brick666 and bricktop
(control-1, worker-2, worker-1, worker-3; homelab#30). Anything specific to the
`chucks-wisdom` app itself (Postgres, reader, importer) lives in that repo,
not here — this repo covers the cluster and would stay useful even if a
different app replaced chuck.

The steps below reflect the **current** live setup (k3s's built-in Traefik
ingress, no Portainer/ingress-nginx) — this replaces an earlier version of
this README from before the Pi 5 redeploy.

## MAIN NODE (control-plane)

```bash
ssh zaphod@<main-node-ip>

curl -sfL https://get.k3s.io | sudo sh -s - server \
  --tls-san <main-node-ip> \
  --write-kubeconfig-mode 644
```

k3s ships Traefik and ServiceLB by default. Keep Traefik; turn ServiceLB off
(`disable: [servicelb]` in `/etc/rancher/k3s/config.yaml`, then
`sudo systemctl restart k3s`): kube-vip is the only load balancer (see
"Front door on the cluster"). Also `embedded-registry: true` there, and
`k3s/registries.yaml` as `/etc/rancher/k3s/registries.yaml` ("Images between
nodes (Spegel)").

The hosts also share a wired segment, a GS308 switch on 10.77.0.0/24 with
static addresses, and k3s runs over it ("Host-to-host traffic on the
cable"). The router can't reach the switch, so **sprawl-worker-3 is the segment's
way out** (2026-12-09): `scripts/gateway sprawl-worker-3` masquerades 10.77.0.0/24
out its Wi-Fi (an nft table of its own, `brick_gateway`, loaded by
`brick-gateway.service`; never `/etc/nftables.conf`, whose `flush ruleset`
would wipe k3s' rules). Until a node's default route moves onto the cable,
its internet stays on its own Wi-Fi. The server's config.yaml has
`node-ip: 10.77.0.20`, `flannel-iface: eth0` and
`tls-san: [<main-node-ip>, 10.77.0.20]`; agents dial `https://10.77.0.20:6443`.

```bash
sudo cat /var/lib/rancher/k3s/server/node-token   # needed by the worker
sudo k3s kubectl get nodes
```

## AGENT NODE (worker)

On a fresh Raspberry Pi OS (64-bit) install, or Debian on an amd64 box, with
SSH key login and passwordless sudo, a DHCP reservation for its Wi-Fi
address, and a cable to the switch with a free 10.77.0.N for it, one command does the steps below, skipping any already done (safe to re-run):

```bash
scripts/join-worker <host> --wired-ip 10.77.0.N --dry-run   # what it would do
scripts/join-worker <host> --wired-ip 10.77.0.N
scripts/rebalance --dry-run            # then, optionally, spread pods onto it
scripts/rebalance
```

`scripts/rebalance [node]` (default: the newest worker) cordons every other
node, the control plane included, restarts the Deployments and StatefulSets
without a local-path volume (and coredns and traefik only with `--all`), and
uncordons them even if it fails or is interrupted. It prints pods and memory
per node before and after.

A Pi 5 whose case fan the firmware doesn't detect (sprawl-worker-1's) is listed in
`CASE_FANS` in `scripts/join-worker`, which puts its fan dtparams in
`/boot/firmware/config.txt` (`dtparam=cooling_fan=on` and a quieter,
always-on first level). Without them the fan never runs. By hand, append
them under a final `[all]` and reboot.

An amd64 node (sprawl-worker-3, the first) joins with the taint
`chuck.io/amd64=true:NoSchedule` in its `/etc/rancher/k3s/config.yaml`
(`node-taint`, read only when the node registers), because most images here
are built for arm64 only. Nothing lands on it unless it tolerates the taint:
node-exporter (tolerates every `NoSchedule`), alloy and node-feature-discovery
(a toleration in their values). wifi-watchdog stays off it
(`kubernetes.io/arch: arm64`): it reloads the Pis' brcmfmac on `wlan0`. A
workload opts in with the toleration once its image is multi-arch. On amd64,
`join-worker` skips the Pi's `cmdline.txt` (a stock kernel has the memory
cgroup on) and installs curl if it's missing.

### GPU node (NVIDIA)

sprawl-worker-3 has an RTX 2060 (#136). The cluster schedules it as `nvidia.com/gpu: 1`
through NVIDIA's device plugin (`nvidia/`), which needs three things on the
host first. Done on sprawl-worker-3 2026-11-29 (Debian 13, Secure Boot off, so the
DKMS module needs no signing):

1. **Driver:** `non-free-firmware` in apt's sources (the GSP firmware is
   there), then

   ```bash
   sudo apt-get install --no-install-recommends linux-headers-amd64 \
     nvidia-kernel-dkms nvidia-smi libcuda1 libnvidia-ml1 libnvidia-cfg1 \
     nvidia-persistenced libnvidia-encode1 libnvcuvid1
   ```

   The packages blacklist nouveau (`/etc/modprobe.d/nvidia-blacklists-nouveau.conf`).
2. **NVIDIA Container Toolkit** from NVIDIA's apt repo (Debian has no
   package): its key into `/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg`,
   its `stable/deb` list into `/etc/apt/sources.list.d/`, then
   `apt-get install nvidia-container-toolkit`.
3. **Drain and reboot.** `nvidia-smi` shows the card, and k3s, finding
   `/usr/bin/nvidia-container-runtime` when the agent starts, adds an
   `nvidia` runtime to its containerd config. k3s already ships the `nvidia`
   RuntimeClass.

NFD labels a node with an NVIDIA GPU `feature.node.kubernetes.io/pci-10de.present=true`
(`nfd/node-feature-rules.yaml`), and the device plugin's DaemonSet runs
only there. A pod that wants the GPU asks for it:

```yaml
spec:
  runtimeClassName: nvidia
  tolerations:
    - {key: chuck.io/amd64, operator: Exists, effect: NoSchedule}
  containers:
    - name: app
      resources:
        limits:
          nvidia.com/gpu: 1
```

The manual steps, for when the scripts can't be used:

1. Turn on memory cgroups. The Pi kernel disables them by default
   (`cgroup_disable=memory` in `/proc/cmdline`), and k3s won't run without
   them. Append to the single line of `/boot/firmware/cmdline.txt`, then
   reboot and check `/sys/fs/cgroup/cgroup.controllers` lists `memory`:

   ```bash
   sudo sed -i '1 s/$/ cgroup_enable=memory cgroup_memory=1/' /boot/firmware/cmdline.txt
   sudo reboot
   ```

2. Give it its static address on the switch, then pin k3s to it before
   installing (see "Host-to-host traffic on the cable"):

   ```bash
   sudo nmcli connection add type ethernet ifname eth0 con-name brick-wired \
     ipv4.method manual ipv4.addresses 10.77.0.N/24 ipv4.never-default yes \
     ipv6.method disabled connection.autoconnect yes
   sudo nmcli connection up brick-wired
   printf 'node-ip: 10.77.0.N\nflannel-iface: eth0\n' | sudo install -D -m 644 /dev/stdin /etc/rancher/k3s/config.yaml
   ```

3. Install the agent at the cluster's exact version (`kubectl get nodes`
   shows it). From your workstation, piping the token straight from the
   control plane so it's never printed:

   ```bash
   ssh <main-node> 'sudo cat /var/lib/rancher/k3s/server/node-token' \
     | ssh <worker-node> 'read -r T; curl -sfL https://get.k3s.io \
         | sudo INSTALL_K3S_VERSION=<version> K3S_URL=https://10.77.0.20:6443 K3S_TOKEN="$T" sh -s - agent'
   kubectl wait --for=condition=Ready node/<worker-node> --timeout=180s
   kubectl label node <worker-node> node-role.kubernetes.io/worker=
   ```

   The label is the `worker` in `kubectl get nodes`' ROLES column. It has to
   come from kubectl: a kubelet may not set `node-role` labels on itself.
   `validate --cluster` reports a node with no role.

The DaemonSets (node-exporter, alloy, kube-vip) start on it by
themselves, and brick9000's board picks it up from Prometheus. Running pods
don't move to a new node on their own; to spread stateless ones onto it,
cordon the other nodes, `kubectl rollout restart` the chosen deployments, and
uncordon. Leave the pods with local-path volumes where they are.

`sprawl-worker-1` (`brick666` until 2026-12-28; the former wardriving Pi 5, SD card) joined this way on
2026-10-08. Some of the old k3s add-ons (CoreDNS, local-path-provisioner,
Traefik) tolerate the control-plane taint, so cordon `sprawl-control-1` too when
moving them, or they land there.

### Removing a node

`brick1982` (a Pi 4 with a touchscreen) was a worker from 2026-10-10 to
2026-10-14, then left to be a display only. To take a node out:

1. Move anything pinned to it first (a `nodeSelector` on its hostname: the
   overwatch scanner was), or the drain leaves it Pending.
2. `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`. The
   PodDisruptionBudgets keep one replica of each two-replica app up.
3. `kubectl delete node <node>`, then on the host
   `sudo /usr/local/bin/k3s-agent-uninstall.sh`.
4. Take it out of `scripts/prune_images.py`'s `NODES`. If the host stays,
   give it its own node-exporter and a static scrape job (as brick9000 and
   brick1982 have, in kube-prometheus-stack's values) so it's still measured.

## Storage

Every PV comes from k3s's local-path provisioner: a folder under
`/var/lib/rancher/k3s/storage` on the node the pod first ran on. Since
2026-12-10 the class reclaims with **Retain** (`storage/local-path.yaml`,
applied by Argo CD; the server has `local-storage.yaml.skip`, like CoreDNS):
a deleted claim leaves its PV `Released` and its folder on disk, never
deleted with it (Loki's logs went that way, homelab-context gotchas.md).

- `BrickVolumeReleased` fires when a PV has been Released for a day.
  Once nothing needs it, delete it by hand: `kubectl delete pv <pv>`, then
  `sudo rm -rf` its folder on its node (`kubectl get pv <pv> -o
  jsonpath='{.spec.local.path}{.spec.hostPath.path}'` names it).
- `scripts/validate --cluster` flags any PV still on Delete.
- A k3s upgrade no longer upgrades the provisioner: bump its image in
  `storage/local-path.yaml` with k3s (its `local-storage.yaml` names it).
- A volume is pinned to its node's name. To move one to another node:
  `scripts/move-volume`. To rename the node under them: `scripts/rename-volumes
  check|stop|undo|start` (its docstring has the steps), which re-creates each PV and
  claim on the same folder; Kafka's are left out, its brokers refill.
- Pods that need sprawl-worker-3 itself (its GPU, disks or Wi-Fi) select the label
  `chuck.io/desktop=true`, set by hand on the node, not its name, so a rename
  doesn't touch them.

## Dependency updates (Renovate)

`renovate/renovate.yaml`: Renovate, self-hosted, a CronJob on sprawl-worker-3 every
Saturday at 06:00 ET, opens update PRs in every homelab repo it lists, from
one global config (no `renovate.json` in the repos, no onboarding PRs). Per
repo: one PR for the minor and patch updates together, one per Argo CD chart,
one per major; at most 5 open. Nothing automerges: each PR's `tests` check
says whether it's green, and the user merges. Not bumped: our own
`whitepatrick/*` images, the images that follow k3s, Python's version
(wherever it's named: base images, `pyproject.toml`, `setup-python`) and
postgres majors (a dump and restore, not a tag). Its token is the `renovate-token` SealedSecret (brick-k8s-secrets
`renovate/`). Run it now: `kubectl -n renovate create job --from=cronjob/renovate renovate-now`.

## Images between nodes (Spegel)

The 2026-09-29 ISP outage showed a pod can't start without the internet when
its node doesn't have the image (rescheduled, or after kubelet image GC):
brick-cicd-config#31. k3s' embedded registry mirror (Spegel) has each node
serve the images it already has to the others, so a pull goes to a peer
first and to the registry only when no node has the image.

- `embedded-registry: true` in the server's (sprawl-control-1's) `/etc/rancher/k3s/config.yaml`.
- `k3s/registries.yaml` as `/etc/rancher/k3s/registries.yaml` on every node:
  a registry listed there with no endpoints is shared between peers.
  `scripts/join-worker` installs it on workers (and restarts a running agent
  when it changes); on the server copy it by hand. A change to either file needs
  `sudo systemctl restart k3s` (the server) or `k3s-agent` (workers), one node at
  a time.
- No extra disk: peers are served from containerd's existing content store
  (measured 2026-11-07: 1.2/5.3/3.3 GB on sprawl-worker-2/brick2000/brick666). It
  can't help with an image no node has, or one kubelet's GC removed
  everywhere; a pull-through cache would (not built).
- Peers talk on TCP 5001 (the nodes have no firewall); images tagged
  `latest` aren't shared.

## Keep workloads off the control plane

The single control plane (sprawl-control-1) runs on an SD card with a SQLite
datastore, so a busy pod there can stall the API server for the whole
cluster. It's tainted so only DaemonSets (which tolerate it) run there:

```bash
kubectl taint node sprawl-control-1 node-role.kubernetes.io/control-plane=:NoSchedule
# sprawl-control-1 also sets it in its config.yaml (node-taint), so it survives a re-register.
```

Applied 2026-10-08, after moving the Pushgateway's volume off it. A pod with a
local-path volume on a tainted node would stay `Pending` after its next
restart, so check `kubectl get pv` first. Keep write-heavy volumes
(Prometheus, Loki, Tempo) on `brick2000`, the only NVMe node.

## Pin each node to its IPv4 address

Both nodes also get a global IPv6 address from the ISP's delegated prefix, and
k3s registers it as a second node IP unless told otherwise. The prefix changes
after an ISP outage (it did on 2026-09-29), leaving the nodes registered with
an address they no longer have: kubelet then logs `failed to validate
secondaryNodeIP` every 10s. The cluster is IPv4-only (pod CIDRs, flannel,
services), so pin each node to its DHCP reservation. On each node, with its
own address:

```bash
echo 'node-ip: <this-node-ip>' | sudo tee /etc/rancher/k3s/config.yaml
sudo systemctl restart k3s         # k3s-agent on the worker
```

Pods keep running across the restart; the API is down for under a minute.
Applied to both nodes on 2026-09-30. Since 2026-12-06 that address is the
node's wired one (next section).

## Host-to-host traffic on the cable

Wi-Fi alone made one big transfer between nodes (films to sprawl-worker-3 at
5 MB/s) queue the sender's ssh, shares and k3s behind it for seconds. So
every node is also on a GS308 switch: 10.77.0.0/24, a static
`brick-wired` NetworkManager connection (never-default, IPv6 off), no
gateway, so the internet and the front door's kube-vip addresses stay on
Wi-Fi. k3s uses the cable: `node-ip` is the wired address,
`flannel-iface` its port (`eno2` on sprawl-worker-3), and agents dial the server
at `https://10.77.0.20:6443` (`K3S_URL` in
`/etc/systemd/system/k3s-agent.service.env`; the server's `tls-san` lists
10.77.0.20). `scripts/join-worker` does all of it, and a re-run moves an
older node over (it restarts the agent). A node whose cable is out goes
NotReady: Wi-Fi doesn't carry k3s any more.

| Node | Wired |
| --- | --- |
| sprawl-control-1 (control plane; sprawl-worker-2 until 2026-12-06) | 10.77.0.20 |
| brick2000 | 10.77.0.21 |
| sprawl-worker-1 | 10.77.0.22 |
| sprawl-worker-3 | 10.77.0.23 (`eno2`) |
| sprawl-worker-2 | 10.77.0.24 |
| sprawl-worker-4 | 10.77.0.25 |
| brick9000 (not in the cluster) | 10.77.0.30 |

## Verify

```bash
sudo k3s kubectl get nodes -o wide   # INTERNAL-IP is IPv4 only
```

## LOCALHOST

Pull the kubeconfig to your workstation, as kubectl's default config (no
`KUBECONFIG` needed; `jenkins/release` in brick-cicd-config uses it too):

```bash
ssh zaphod@<main-node-ip> sudo cat /etc/rancher/k3s/k3s.yaml \
  | sed "s/127.0.0.1/<main-node-ip>/" > ~/.kube/config && chmod 600 ~/.kube/config

kubectl get nodes
```

(Older notes use `~/.kube/chuck-config`: the same cluster and credentials,
retired.)

## Repo layout

- `dashboard/` — Kubernetes Dashboard (v2.7.0, last release with a static
  manifest) + an `admin-user` service account. Deploy:

  ```bash
  kubectl apply -f dashboard/dashboard.yaml
  kubectl apply -f dashboard/dashboard-admin-user.yaml
  kubectl apply -f dashboard/dashboard-ingress.yaml
  ```

  Exposed on the LAN at `https://dashboard.brick.nozdormu.cloud` (see "LAN
  names for ingresses" below). `dashboard-ingress.yaml`
  is a Traefik `IngressRoute` (not a plain `networking.k8s.io/Ingress` —
  the `service.serverstransport` annotation on a plain Ingress silently
  doesn't apply on this Traefik v3 build, so `IngressRoute`'s native
  `serversTransport` field is used instead) referencing a `ServersTransport`
  with `insecureSkipVerify`, since the dashboard's backend only speaks
  HTTPS with a self-signed cert. The route itself runs on Traefik's
  `websecure` entrypoint with `tls: {}` (Traefik's own default self-signed
  cert) — plain HTTP won't work here regardless of backend config, since
  the Dashboard's frontend refuses to allow sign-in unless served over
  HTTPS or from `localhost`. Expect a browser cert warning to click
  through (self-signed, same as the tunnel approach this replaced). Mint
  a login token from the control-plane node:

  ```bash
  ssh zaphod@<main-node-ip> 'sudo k3s kubectl -n kubernetes-dashboard create token admin-user'
  ```

- `monitoring/` — `kube-prometheus-stack` Helm values, **installed** (2026-09-21).
  Apply the namespace once, then install/upgrade with `helm upgrade --install`,
  which is idempotent, rather than a one-shot `helm install`:

  ```bash
  kubectl apply -f monitoring/monitoring-namespace.yaml
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
  helm repo update
  helm upgrade --install kube-prometheus-stack prometheus-community/kube-prometheus-stack --version 91.5.0 \
    --namespace monitoring -f monitoring/kube-prometheus-stack/kube-prometheus-stack-values.yaml
  ```

  Grafana is exposed on the LAN via a plain Traefik `Ingress` (`monitoring/grafana-ingress.yaml`,
  applied separately — `kubectl apply -f monitoring/grafana-ingress.yaml`) at
  `https://grafana.brick.nozdormu.cloud` (see "LAN names for ingresses"
  below;
  no `IngressRoute`/`ServersTransport` needed here, unlike the dashboard,
  since Grafana serves plain HTTP rather than self-signed HTTPS). Login is
  admin / the hardcoded `adminPassword` in the values file — see the repo's
  secrets-management todo. Any app repo can auto-register a dashboard by
  applying a `ConfigMap` labeled `grafana_dashboard: "1"` in its own namespace
  (the sidecar watches cluster-wide); `chucks-wisdom` does this for the
  importer's dashboard.

  Prometheus itself is exposed the same way at
  `https://prometheus.brick.nozdormu.cloud`
  (`monitoring/prometheus-ingress.yaml`, applied separately), so
  `brick-status` on brick9000 (see `brick-cicd-config`) can query it. It has
  no login, so anyone on the LAN can run queries; that was a deliberate
  choice. An IP allowlist (Traefik `ipAllowList` middleware) does **not** work
  here: Traefik's service uses `externalTrafficPolicy: Cluster`, so k3s's
  ServiceLB rewrites every client's source address before Traefik sees it, and
  the allowlist blocks everyone.

- `monitoring/loki/` — Grafana Loki (single-binary mode, filesystem storage,
  4-day retention via the compactor), **installed** (2026-09-21). Deliberately
  minimal for this cluster's size: SimpleScalable components (`read`/`write`/
  `backend`), the nginx `gateway`, memcached-based caching, MinIO, the test
  suite, and the canary are all disabled — this is a single pod writing to a
  10Gi PVC, scheduled on `brick2000` (`chuck.io/storage-node=true`, same as
  Postgres) so it doesn't compete with `sprawl-worker-2`'s small SD card. Install:

  ```bash
  helm repo add grafana https://grafana.github.io/helm-charts
  helm repo update
  helm upgrade --install loki grafana/loki --version 7.3.0 \
    --namespace monitoring -f monitoring/loki/loki-values.yaml
  ```

- `monitoring/tempo/` — Grafana Tempo (single-binary mode, filesystem
  storage, 4-day retention via the compactor), same minimal single-pod
  pattern as Loki, on `brick2000`. Install:

  ```bash
  helm repo add grafana-community https://grafana-community.github.io/helm-charts
  helm repo update
  helm upgrade --install tempo grafana-community/tempo --version 2.4.0 \
    --namespace monitoring -f monitoring/tempo/tempo-values.yaml
  ```

- `monitoring/otel-collector/` — OpenTelemetry Collector (`deployment` mode,
  not `daemonset` — it just receives OTLP over the network from app pods,
  no host-level log/metric collection). Traces-only: the receivers/pipelines
  for logs and metrics are nulled out, and the only exporter is `otlp` to
  `tempo.monitoring.svc.cluster.local:4317`. importer's existing
  Prometheus-native custom metrics deliberately stay on their current scrape
  path rather than being routed through this collector too. Install:

  ```bash
  helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts
  helm repo update
  helm upgrade --install otel-collector open-telemetry/opentelemetry-collector \
    --namespace monitoring -f monitoring/otel-collector/otel-collector-values.yaml
  ```

  `chucks-wisdom`'s reader and importer send OTLP traces to
  `otel-collector-opentelemetry-collector.monitoring.svc.cluster.local:4317`.

- `monitoring/pushgateway/` — Prometheus Pushgateway, for batch jobs whose
  pods are gone before Prometheus would scrape them (`wigle-sync`'s hourly
  CronJob pushes to
  `http://pushgateway-prometheus-pushgateway.monitoring.svc.cluster.local:9091`).
  Scraped via the chart's `ServiceMonitor` with `honorLabels`. Install:

  ```bash
  helm upgrade --install pushgateway prometheus-community/prometheus-pushgateway \
    --namespace monitoring -f monitoring/pushgateway/pushgateway-values.yaml
  ```

- `debug/` — a node-problem-detector `DaemonSet` for `kube-system`.

- `nfd/` — [Node Feature Discovery](https://github.com/kubernetes-sigs/node-feature-discovery),
  **installed** (2026-10-12), for one job: label whichever node has a
  monitor-mode Wi-Fi dongle plugged in, `feature.node.kubernetes.io/wifi-monitor=true`
  (`nfd/node-feature-rules.yaml`), so a capture DaemonSet follows the dongle
  between nodes within about a minute. It discovers only USB and PCI display controllers, and applies only
  its rules (this one and the GPU's, `pci-10de.present`), so nodes don't collect NFD's default labels. The master stays
  off sprawl-worker-2. The dongle's USB ID is also in `scripts/join-worker`
  (`MONITOR_RADIOS`), which names it `wlmon0` and keeps NetworkManager off it.
  Install:

  ```bash
  kubectl apply -f nfd/nfd-namespace.yaml
  helm repo add nfd https://kubernetes-sigs.github.io/node-feature-discovery/charts
  helm upgrade --install node-feature-discovery nfd/node-feature-discovery --version 0.19.0 \
    --namespace node-feature-discovery -f nfd/nfd-values.yaml
  kubectl apply -f nfd/node-feature-rules.yaml
  ```

- `nvidia/` — NVIDIA's [device plugin](https://github.com/NVIDIA/k8s-device-plugin)
  (Argo CD app `nvidia-device-plugin`, chart 0.20.2) in the `nvidia`
  namespace: a GPU node's card becomes `nvidia.com/gpu` (see GPU node, above).
  It runs where NFD found an NVIDIA GPU, under the `nvidia` runtime.
  For `scripts/validate`: `helm repo add nvdp https://nvidia.github.io/k8s-device-plugin`.

- `strimzi/` and `kafka/` — Kafka on the cluster, through the
  [Strimzi](https://strimzi.io) operator (1.3.1, Kafka 4.3.1), both Argo CD
  apps. `strimzi/`: the operator's values; it runs in `strimzi` and watches
  only `brick-kafka`, and its chart brings the Kafka CRDs (`apps/strimzi.yaml`,
  server-side apply: they're too big for client-side). `kafka/kafka.yaml`: the
  cluster, KRaft with three combined controller and broker nodes (one
  `KafkaNodePool`), 5Gi each, all on brick2000 because their volumes are
  local-path; the entity operator (topics and users) runs off it.
  `apps/kafka.yaml` retries until the CRDs exist, so a fresh cluster
  converges in either order. Clients use
  `kafka-kafka-bootstrap.brick-kafka.svc` (9092 plain, 9093 TLS). Topics and
  users are `KafkaTopic` and `KafkaUser` resources in `brick-kafka`: so far
  `wigle-sync.files` (`kafka/topic-wigle-sync-files.yaml`), wigle-sync's
  compacted ledger of uploads (wigle-sync#21), and its follows-me topics
  (wigle-sync#83): `wigle-sync.sightings`, each drive's Bluetooth devices,
  kept a year, and `wigle-sync.follows`, the newest candidate list; and
  `home-assistant.batteries`, Home Assistant's battery sensors (the Ring
  cameras), compacted, for brick9000's board. Off the cluster: the `lan`
  listener, `brick2000.local:31090` (brokers 31091-31093), TLS from the
  cluster CA and a `KafkaUser`'s SCRAM-SHA-512 password (`user-*.yaml`; so
  far `brick-status`, read-only on that topic). ACLs are on (`simple`); the
  in-cluster listeners have no authentication, so their clients are
  `ANONYMOUS`, a super user, as before. The cluster CA renews in October 2027:
  hosts off the cluster then need its new `ca.crt`. Without Argo:

  ```bash
  kubectl apply -f strimzi/strimzi-namespace.yaml -f kafka/kafka-namespace.yaml
  helm upgrade --install strimzi oci://quay.io/strimzi-helm/strimzi-kafka-operator --version 1.3.1 \
    --namespace strimzi -f strimzi/strimzi-values.yaml
  kubectl apply -f kafka/kafka.yaml -f kafka/topic-*.yaml -f kafka/user-*.yaml
  ```

- `traefik/` — overrides for the Traefik k3s installs itself, as a
  `HelmChartConfig` that k3s's Helm controller merges into its chart: two
  replicas spread across the workers (never the control plane), with a `PodDisruptionBudget` (`minAvailable:
  1`), so the web UIs keep answering while one Traefik pod moves or restarts.
  Apply with `kubectl apply -f traefik/traefik-helmchartconfig.yaml`. CoreDNS,
  the other add-on in the request path, stays at one replica: k3s rewrites its
  manifest whenever the server restarts, so a scaled-up CoreDNS doesn't stick.

- `secrets/` — the [Sealed Secrets](https://github.com/bitnami/sealed-secrets) controller, so real secret values never sit in git as plaintext. Install:

  ```bash
  kubectl apply -f secrets/sealed-secrets-namespace.yaml
  helm upgrade --install sealed-secrets oci://registry-1.docker.io/bitnamicharts/sealed-secrets --version 2.20.0 \
    --namespace sealed-secrets -f secrets/sealed-secrets/sealed-secrets-values.yaml
  ```

  **Pi note:** first-boot RSA-4096 keypair generation took ~80s on a Pi 5 node — well past the chart's default ~30s liveness/readiness budget, which killed and restarted the pod before it ever finished. `sealed-secrets-values.yaml` enables a generous `startupProbe` to fix this; if you ever see the controller stuck crash-looping right after install with no error in its logs (just `"Searching for existing private keys"` and nothing after), this is why.

  `secrets/sealed-secrets-public-cert.pem` is the controller's public cert (safe to commit — public key only), fetched via:

  ```bash
  kubeseal --controller-name=sealed-secrets --controller-namespace=sealed-secrets --fetch-cert > secrets/sealed-secrets-public-cert.pem
  ```

  **The resulting `SealedSecret` YAMLs do NOT live in this repo** — this repo
  is public, and while the ciphertext is safe by design, its safety depends
  entirely on the controller's private key never leaking for as long as git
  history exists. No reason to make that bet publicly. They live in the
  private companion repo [`brick-k8s-secrets`](https://github.com/operations-ivy/brick-k8s-secrets)
  instead, at the same relative path they'd be applied from here. To seal a
  new secret:

  ```bash
  kubectl create secret generic <name> --namespace <ns> --dry-run=client \
    --from-literal=key1=value1 --from-literal=key2=value2 -o yaml | \
  kubeseal --cert secrets/sealed-secrets-public-cert.pem --format yaml \
    > ~/code/brick-k8s-secrets/path/to/<name>-sealedsecret.yaml

  kubectl apply -f ~/code/brick-k8s-secrets/path/to/<name>-sealedsecret.yaml
  ```

  The resulting `SealedSecret` YAML is safe to commit — only the in-cluster controller can decrypt it. **Sealing a value is not a substitute for keeping a durable copy of it** (KeePass, etc.) — once sealed there's no way to read the plaintext back out except by pulling the live decrypted `Secret` off the running cluster, so save the value somewhere you control before or as you seal it, not only in git.

## LAN names for ingresses

Every web UI is at `https://<app>.brick.nozdormu.cloud` (`grafana`,
`prometheus`, `wigle`, `reader`, `dashboard`, and `jenkins`, whose Ingress
comes from its Helm release in `brick-cicd-config`), through one front door: Caddy on
brick9000 (`brick-cicd-config`, "Ports 80 and 443"). It holds a Let's Encrypt
wildcard certificate and forwards each name to Traefik on either node, which
routes by that name like any other host. So an ingress only needs its new host
name; TLS ends at brick9000, and the hop to Traefik is plain HTTP on the LAN
(the Dashboard's is HTTPS to Traefik's `websecure` entrypoint).

brick9000 is the front door rather than Traefik so that the status board,
which lives there, stays reachable when the cluster is down.

The names resolve on every device, phones included, with nothing to install:

- **Public DNS** (Porkbun): one record, `A *.brick` to `192.168.1.221`.
- **The router's DNS** drops public answers that point at private addresses
  (DNS rebinding protection), so each name also has an entry in its static DNS
  host table, pointing at `192.168.1.221`. No wildcards there: **a new ingress
  needs a router entry**, as well as its host name in the manifest.

### Front door on the cluster (since 2026-10-17)

brick9000's hardware died on 2026-10-17, and the front door moved onto the
cluster (`front-door/`, Argo CD app `front-door`): the same Caddy (image
built from brick-cicd-config's `brick9000/proxy`, the Porkbun DNS plugin, the
same Let's Encrypt wildcard by DNS-01) as a one-replica Deployment on
brick2000, its certificates on a local-path volume, its Caddyfile in a
ConfigMap. It forwards each name to Traefik's Service in the cluster;
`status` and `volume` (brick-status, on brick9000) answer 503.

- **The address:** kube-vip (DaemonSet on the workers, `kube-system`) holds
  `192.168.1.221`, brick9000's old address, on one worker at a time and moves
  it if that worker goes (Lease election, gratuitous ARP on `wlan0`; a test
  failover lost about a second). So the router's DNS entries and the public
  record didn't change. It only handles Services of class
  `kube-vip.io/kube-vip-class`.
- **kube-vip is the only load balancer.** k3s's ServiceLB is disabled on
  the server and Traefik's Service is a ClusterIP (only Caddy reaches it).
  ServiceLB blanked the front door's Service status whenever the node list
  changed, despite its loadBalancerClass; kube-proxy then dropped its rules
  for 192.168.1.221 and ServiceLB's own hostPort for Traefik answered
  instead, with Traefik's self-signed default certificate. Every `*.brick`
  name showed a certificate warning from 2026-10-17 23:53 until 2026-10-19.
  The Service also lists the address in `externalIPs`, which kube-proxy
  routes from the spec, because kube-vip itself empties the status between
  losing and regaining its lease. `scripts/validate` checks both
  (`--cluster` for ServiceLB).
- **192.168.1.221 belongs to the front door, never to a host again.**
  brick9000 comes back on an address of its own (brick-cicd-config README,
  "When brick9000 comes back"). Hosts outside the cluster are reached by
  name (`brick9000`, `brick1982`), which the router's DNS resolves from each
  DHCP lease, so a host that moves needs no change here.
- **FrontDoorDown** (critical) fires when the `front-door` scrape job fails
  for 5 minutes. That job fetches Prometheus' own metrics through
  `https://prometheus.brick.nozdormu.cloud`, the way a browser goes: router
  DNS, the address, Caddy's certificate, Traefik. A wrong certificate, a
  missing address or a second host answering ARP for it all fail it.
- **The Porkbun API keys** are the `porkbun` SealedSecret
  (brick-k8s-secrets `front-door/`); the plaintext is in `~/.config/porkbun`
  on the laptop.
- **The image** is `whitepatrick/brick-proxy` on Docker Hub, pinned by
  digest. To change Caddy or the plugin, bump the Dockerfile's versions
  (brick-cicd-config `brick9000/proxy`), build with a new tag and pin it here:

```bash
cd ~/code/brick-cicd-config
docker buildx build --builder brick2000-arm64 --platform linux/arm64 \
  -t docker.io/whitepatrick/brick-proxy:<caddy>-porkbun<plugin> --push brick9000/proxy
```

- `status` redirects to Grafana's hosts dashboard (the board's web mirror
  ran on brick9000); `volume` answers 503 until brick9000 is back.

### deps.brick.nozdormu.cloud: the technical map (since 2026-12-10)

Six views drawn with d3, in the Retro CRT theme, served by Caddy straight
from ConfigMaps (like the timeline): **topology** (hosts, the cable, Wi-Fi,
the internet), **dependencies** (every workload and what its config names:
services, hosts, outside sites, volumes, routes), **data flow** (curated
Sankey diagrams, one per flow), **storage** (each host's real disks with the
claims on them), **placement** (what each node runs, by its requests) and
**routes** (a request's way from the router to a node). Click anything for
detail; keys 1-6 switch views.

- **Two halves.** `front-door/deps/topology.yaml` is curated: hosts,
  addresses, links, outside services, the Caddy routes and the data flows,
  each hop with its source in the repos. The rest is live: the `deps-feed`
  CronJob (`front-door/deps.yaml`) reads the cluster and Prometheus every ten
  minutes and writes `cluster.json` into its own ConfigMap `deps-feed`.
- **What talks to what** comes from each workload's env, args and mounted
  ConfigMaps: a `name.namespace` service, a `://name:port` in its own
  namespace, a curated host's address or name, a curated outside domain. The
  feed records where it found one (`env LOKI_URL`), never the value, and
  never reads Secrets (its ClusterRole only lists, and has no `secrets`).
- **Edit** the files in `front-door/deps/` and run `scripts/build-deps`,
  which writes `front-door/deps-site.yaml` (Argo CD doesn't read
  subfolders). `tests/test_deps.py` fails while it's stale, and checks every
  flow hop names something real. Vendored files: `front-door/deps/vendor/README.md`.
- **Health:** `deps_feed_success` and `deps_feed_last_success_timestamp_seconds`
  in the Pushgateway; a failed run is BrickJobFailed. A failed run keeps the
  last `cluster.json`.

### No more .local names

The last one, `grafana.local`, was retired on 2026-10-10 once wigle-console
0.1.6 linked to `https://grafana.brick.nozdormu.cloud` instead. sprawl-worker-2 no
longer announces anything over mDNS (its `mdns-alias@.service` unit is gone).
brick9000 still answers `jenkins.local` with a redirect, from brick-cicd-config.

## Native arm64 image builds

App images are built natively on `brick2000` rather than under qemu on the
laptop. A buildx builder on the laptop drives BuildKit running in a container
there over SSH, with its cache on the NVMe. One-time setup (needs `zaphod` in
the `docker` group on brick2000, which it is):

```bash
docker context create brick2000 --docker "host=ssh://zaphod@192.168.1.170"
docker buildx create --name brick2000-arm64 --driver docker-container --platform linux/arm64 \
  --buildkitd-config build/buildkitd.toml --bootstrap brick2000
```

Then build (and push, with the laptop's `docker login`) from any app repo:

```bash
docker buildx build --builder brick2000-arm64 --platform linux/arm64 \
  -t whitepatrick/<image>:<version> --push .
```

`build/buildkitd.toml` caps the build cache at 5GB (least recently used
layers go first, never below 1GB). Note that the legacy `gckeepstorage` option
maps to BuildKit's *reserved* space, a floor rather than a cap, which is why
the config uses `maxUsedSpace`. Creating the `brick2000` context also
auto-registers a `brick2000` builder that uses Docker 20.10's built-in BuildKit
v0.8; use `brick2000-arm64` instead.

## Movies: 480p copies for the Retroid (media/)

Movies live on sprawl-worker-3 in `/srv/extra/movies/library` (its ssd2, any folder
layout; on brick2000's USB drive until 2026-12-10). The `movies-480p` CronJob
(namespace `media`) makes a 480p H.264/AAC MP4 of each one in
`/srv/extra/movies/480p`, at the same relative path,
for the Retroid Pocket 2+'s 640x480 screen: about a quarter of the size, and
the same picture there.

- **When:** every 30 minutes it converts whatever is new, one file at a time.
  A file changed in the last 10 minutes (still being copied in) waits.
- **Gentle:** two of sprawl-worker-3's sixteen threads, `nice 19`, and the `media-batch`
  PriorityClass (below every other pod, never preempts). About 1.2-1.7x real
  time per movie.
- **Safe:** a copy is written to a dotted `.part` file and renamed when done;
  originals are never changed. A file ffmpeg can't read gets a
  `<name>.mp4.failed` marker and is skipped; delete the marker to retry.
  Picture subtitles are dropped, text ones kept. No network (default-deny).
- **Same name, two videos** (`X.mkv` and `X.mp4` in one folder, the names
  compared ignoring case): the first in byte order keeps `X.mp4`, the others
  get `X.<extension>.mp4` (`X.mp4.mp4`), and each run logs a `same name:` line.
- **Pictures, subtitles and metadata** beside a video (`poster.jpg`,
  `X.jpg`, `X.srt`, `info.json`, `X.nfo`; the laptop's ingest ships them)
  are copied to the same path under `480p`, again when the original changes.
- **Always encoded:** every copy is an x264 encode, even of a video that is
  already 480p H.264. From 2026-11-23 to 11-30 such a video's stream was
  copied as it was, which kept rips whose only keyframe is the first frame;
  RetroArch's player on brick9000 decodes that frame wrong and the whole
  film smears (Wrath of the Ninja). The workers use the same encode.
- **Making a copy again:** `touch <copy>.redo` beside it (`X.mp4.redo`). The
  CronJob or a worker encodes it again; the old copy stays until the new
  one replaces it in one rename, then the marker goes.
- **The workers run on sprawl-worker-3** (`media/convert-workers.yaml`, since
  2026-11-30: heavy compute runs some pods there): two, six threads each.
  They read originals straight from `/srv/extra/movies/library` and send
  copies back to `movies-convert-server`, on the same node. `RATE` is
  200M there; it was 2M while the server was on brick2000's Wi-Fi. The
  CronJob converts too.
- **Where `/srv/extra` lives** (since 2026-12-10, replacing brick2000's USB
  `/extra`): sprawl-worker-3's NVMe root holds `brick-games`, `cameras` and
  `backups`; `games`, `movies`, `music`, `music_files` and `wd` are bind
  mounts from `/srv/ssd2/extra` (fstab, `x-systemd.requires-mounts-for`),
  over `chattr +i` empty mountpoints, so a missing ssd2 can't be written
  through to the root disk. `BrickExtraNotMounted` watches the five binds.
- **The cold copy** (`media/extra-cold-copy.yaml`): `/srv/extra` copied
  nightly at 02:15 to `/srv/ssd1/extra-cold` (ssd1 is cold storage: 20 MB/s,
  never `--delete`), only with every `.brick-mounted` marker present. A
  night's run: `kubectl -n media logs job/<latest extra-cold-copy>`.
- **The script** is `media/convert-480p.sh`; `media/movies-script.yaml` is
  generated from it with `scripts/media-configmap` (`tests/test_media.py`
  checks they match). Logs: `kubectl -n media logs job/<latest>` or Loki,
  `{namespace="media"}`.

## Image retention: current + previous only

No compliance requirements, so only the two newest versions of each app image
are kept: on Docker Hub, in each node's containerd image store, and locally.
Neither kubelet image GC (disk-pressure based) nor Docker Hub (no retention on
this plan) can express "keep the last two versions", so
`scripts/prune_images.py` does it explicitly. brick-cicd-config's
`prune-images` Jenkins job runs it with `--apply` nightly; by hand:

```bash
scripts/prune_images.py            # dry run: shows what would go
scripts/prune_images.py --apply    # delete
```

Versions are ordered by semver and "newest" comes from Docker Hub. An image a
node is still running can't be removed there and is reported instead. A node
that's cordoned and NotReady (parked, like a powered-off Pi awaiting its
replacement) is skipped; any other node it can't reach fails the job. Hub
deletes use `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN` if set, otherwise the token
`docker login` stored. Add new app repos to `REPOS` in the script.

## Log & trace retention policy (2026-09-21, revised to 4 days 2026-09-22)

Kept to 4 days end-to-end, at every layer, to keep storage bounded on both
Pis:

- **Loki** (`monitoring/loki/`): `limits_config.retention_period: 96h`,
  compactor-enforced.
- **Tempo** (`monitoring/tempo/`): `tempo.retention: 96h`, compactor-enforced.
- **Prometheus** (`monitoring/kube-prometheus-stack/`): `retention: 72h`
  (24h until 2026-10-01), with `retentionSize: 8GB` as the hard cap on its
  10Gi volume on `brick2000`.
- **journald**, every node: `/etc/systemd/journald.conf.d/retention.conf`
  sets `MaxRetentionSec=4day` plus a hard `SystemMaxUse` size cap as a
  belt-and-suspenders limit (`300M` on `sprawl-worker-2` — only 20G free on its SD
  card; `2G` on `brick2000`, which has far more headroom; `1G` on `sprawl-worker-1`,
  an SD card with plenty free). Raspberry Pi OS
  on Trixie ships `40-rpi-volatile-storage.conf` (`Storage=volatile`), so
  without `Storage=persistent` the journal is lost on every reboot and these
  limits never apply; `sprawl-worker-2` lost the evidence of the 2026-09-29 DNS
  outage that way. Not tracked as a
  manifest since it's host config, not cluster config — reapply by hand if
  either Pi is ever reimaged:

  ```bash
  ssh zaphod@<node-ip> "sudo mkdir -p /etc/systemd/journald.conf.d && \
    sudo tee /etc/systemd/journald.conf.d/retention.conf >/dev/null <<'EOF'
  [Journal]
  Storage=persistent
  MaxRetentionSec=4day
  SystemMaxUse=<300M on sprawl-worker-2, 2G on brick2000, 1G on sprawl-worker-1>
  EOF
  sudo systemctl restart systemd-journald"
  ```

- **kubelet container logs** (pod stdout/stderr, `/var/log/pods`): no change
  needed — both nodes run plain `k3s agent`/`k3s server` with no kubelet-arg
  overrides, so it's already on the upstream kubelet defaults
  (`containerLogMaxSize: 10Mi`, `containerLogMaxFiles: 5` = 50Mi/container
  cap). That's size-bounded, not age-bounded, but was already safe from
  unbounded growth — no explosion risk, just not framed in days like the
  other two layers.
- `rsyslog` is inactive on both nodes (journald-only logging), so there's no
  separate flat-file `/var/log/syslog` growth to manage — the small existing
  `/etc/logrotate.d/` entries on `brick2000` (e.g. `prometheus-node-exporter`,
  from its apt package) are unrelated to this and were left alone.

## Argo CD (GitOps)

Argo CD deploys the cluster's workloads from git (#42), at
`https://argocd.brick.nozdormu.cloud` (local `admin`; the password is in
KeePass). `argocd/`:

- `argocd-values.yaml`: the chart's values. Non-HA, no SSO, no
  ApplicationSets, no notifications (alerts come from Prometheus).
- `root.yaml`: the app of apps. It keeps `argocd/apps/` on `main` in sync,
  one `Application` per workload there.
- `apps/argocd.yaml`: Argo CD managing its own install (its chart pinned
  there, like every app's).
- `theme/`: the UI's Retro CRT stylesheet (homelab-context `docs/theme.md`),
  the ConfigMap `argocd-styles-cm` that argocd-server serves as `ui.cssurl`.
  `scripts/argocd-theme` writes it from the UI bundle: every rule that sets a
  color, remapped onto the palette, plus Terminus (`terminus.woff2`, OFL-1.1,
  `OFL.txt`). Run it again after an Argo CD chart bump.

The admin password hash and the server key are `argocd-secret`, a
SealedSecret in brick-k8s-secrets (`argocd/`), so the chart doesn't create
that Secret.

`apps/secrets.yaml` syncs every SealedSecret in brick-k8s-secrets (over SSH,
with a read-only deploy key), and `apps/sealed-secrets.yaml` the controller.
Both are automated without prune: a secret is only ever removed by hand.

### Bootstrap (once, or rebuilding the cluster)

```bash
kubectl apply -f argocd/argocd-namespace.yaml
kubectl apply -f ../brick-k8s-secrets/argocd/argocd-secret-sealedsecret.yaml
# Argo's read-only deploy key for the private brick-k8s-secrets (it can't
# read that repo, where this lives, without it):
kubectl apply -f ../brick-k8s-secrets/argocd/repo-brick-k8s-secrets-sealedsecret.yaml
helm repo add argo https://argoproj.github.io/argo-helm
helm upgrade --install argocd argo/argo-cd --version 10.10.5 \
  --namespace argocd -f argocd/argocd-values.yaml
kubectl apply -f argocd/root.yaml
```

From then on, Argo CD manages its own install and every app in `apps/`.
To change the admin password, seal a new `argocd-secret` (bcrypt hash in
`admin.password`, a fresh `admin.passwordMtime`, the same or a new
`server.secretkey`).

### Trying a branch before merging

Every app follows `main`, so a merge is a deploy. To try a branch on the
cluster first:

```bash
scripts/trial-branch overwatch my-branch   # the app follows the branch
scripts/trial-branch --list                # what's on a branch
scripts/trial-branch overwatch main        # back to main, after the merge
```

For an app repo it moves the app to that repo's branch; for a Helm release
here it moves the values to this repo's branch (the chart stays pinned).
`root.yaml` ignores that field and the trial label, so root doesn't undo it,
and `ArgoAppOnBranch` alerts if an app is still on a branch a day later.

### Moving an app in

Add `argocd/apps/<app>.yaml` without `automated` sync, merge it, and check
the app shows **Synced** with no diff against what's live. Then turn on
`automated` (with `prune` and `selfHeal`) in a second PR. After that, a merge
is a deploy, and a change made by hand is put back.

## Checking changes before they reach the cluster

```bash
scripts/validate             # static: parse, render every chart, unknown values keys
scripts/validate --cluster   # also read-only checks against the live cluster
python3 -m unittest discover -s tests -v   # unit tests for scripts/
```

`validate.yaml` lists each Helm release with its values file; the chart and
its version come from the release's Argo CD Application, the one place it's
pinned (Renovate bumps it there; `helm pull --repo`, so no `helm repo add`).
`scripts/validate` renders each one with `helm template`, and flags any values key the chart (with its sub-charts)
doesn't have: Helm ignores those silently, so a typo, or a key a chart version
dropped, is a no-op nobody notices. It found six on 2026-10-10, all proven
no-ops by rendering with and without them, and removed. Blocks the chart
passes through as free-form config are listed under `freeform`.

With `--cluster` it also runs a server-side dry run and `kubectl diff` of every
manifest (drift between `main` and the cluster has happened: an applied but
unmerged commit), compares each release's live values with its file, and
checks that every Deployment is available, every PodDisruptionBudget allows a
disruption, and only DaemonSets run on the control plane. `debug/` is
checked but not expected on the cluster, and `expected_drift` lists diff lines
that always differ (the Dashboard's CSRF key). Run it before and after a
change; it exits 1 on any problem.

Everything here is plain `kubectl apply -f` (static manifests) or `helm
upgrade --install` (things already packaged as a Helm chart) — no Terraform.
It was tried for the dashboard's namespace/RBAC but dropped as unneeded
tooling overhead for a single-operator homelab cluster this size.

For deploying the `chucks-wisdom` app itself once this cluster is up, see
that repo's `k8s_config/CLUSTER_SETUP.md`.
