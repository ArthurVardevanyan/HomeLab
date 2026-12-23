// Command dns-anycast-guard is the OKD-side, health-aware withdrawal guard for
// the anycast DNS VIP 10.101.9.53 — see issue #964 (phase 3).
//
// # Background
//
// The anycast VIP is advertised from two sites. The dc1 Pi (kube-vip BGP)
// advertises 10.101.9.53/32 and wins while it is up; OKD (MetalLB + frr-k8s)
// advertises the wider 10.101.9.0/26 aggregate as the fallback. Phase 1 tied the
// advertisement to node/site liveness. Phase 3 ties it to application health:
// when a site's sable-dns cannot answer DNS, that site must stop attracting
// anycast traffic so queries fall through to the healthy site.
//
// On the Pi this is handled by a DNS-aware readiness probe plus kube-vip's
// endpoint-aware reconciliation (the /32 is only reconciled while a Ready
// sable-dns endpoint exists on the node). On OKD the /26 pool aggregate is NOT
// endpoint-aware, so this guard bridges that gap: it probes the site-local
// sable-dns backends and creates or deletes the BGPAdvertisement that makes
// frr-k8s advertise the /26 across all seven speakers.
//
// # What it must never do
//
// The guard only ever toggles the advertisement-only BGPAdvertisement CRD. It
// never creates, modifies, or deletes any traffic-serving object (Service,
// IPAddressPool, the sable-dns workload). Withdrawing the route must not disturb
// the thing that answers traffic.
//
// # Probe
//
// The guard reads the Endpoints of the site-local sable-dns Service and sends a
// real DNS query straight to a Ready backend's pod IP:
//
//   - never via the anycast VIP 10.101.9.53 — the other site could answer it;
//   - never via cluster DNS — its upstream resolvers include the VIP.
//
// Any valid DNS reply counts as healthy. A SERVFAIL means the listener is alive
// and the fault is upstream: the two sites share forwarders, so withdrawing the
// /26 would not help and would only flap the route. Only a listener that does
// not answer at all (no endpoints, or no reply before the timeout) counts as a
// failure — that is the blackhole this guard exists to prevent.
//
// # Hysteresis
//
// Withdraw after FAILURE_THRESHOLD consecutive probe failures (default 3, ~15s
// at the default 5s interval); re-advertise only after SUCCESS_THRESHOLD
// consecutive successes. Every probe and every transition is logged.
package main

import (
	"context"
	"flag"
	"fmt"
	"log/slog"
	"net"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/miekg/dns"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
)

// bgpAdvertisementGVR is the MetalLB BGPAdvertisement resource. It is used with
// the dynamic client + unstructured objects so the guard does not depend on
// MetalLB's generated API types (and therefore not on a MetalLB version).
var bgpAdvertisementGVR = schema.GroupVersionResource{
	Group:    "metallb.io",
	Version:  "v1beta1",
	Resource: "bgpadvertisements",
}

type config struct {
	// Probe target: the site-local sable-dns Service whose Endpoints we read to
	// find Ready backend pod IPs, and the port + query name used for the DNS test.
	probeNamespace string
	probeService   string
	probeDNSPort   string
	probeQueryName string

	probeInterval time.Duration
	probeTimeout  time.Duration

	// Anti-flap hysteresis.
	failureThreshold int
	successThreshold int

	// The BGPAdvertisement this guard owns (creates when healthy, deletes when
	// unhealthy). It is advertisement-only: deleting it withdraws the /26 route
	// but leaves the anycast Service, IPAddressPool and sable-dns untouched.
	advertiseName      string
	advertiseNamespace string
	ipAddressPool      string
	aggregationLength  int
	localPref          int
	communities        []string
}

func loadConfig() config {
	cfg := config{}
	flag.StringVar(&cfg.probeNamespace, "probe-namespace", envOr("PROBE_NAMESPACE", "sable-dns"), "namespace of the site-local sable-dns Service")
	flag.StringVar(&cfg.probeService, "probe-service", envOr("PROBE_SERVICE", "sable-dns-service"), "name of the site-local sable-dns Service (headless; its Endpoints list the backend pod IPs)")
	flag.StringVar(&cfg.probeDNSPort, "probe-dns-port", envOr("PROBE_DNS_PORT", "8053"), "port the sable DNS listener serves on the pod")
	flag.StringVar(&cfg.probeQueryName, "probe-query-name", envOr("PROBE_QUERY_NAME", "example.com"), "DNS name used for the probe query")
	flag.DurationVar(&cfg.probeInterval, "probe-interval", envDurationOr("PROBE_INTERVAL", 5*time.Second), "interval between probes")
	flag.DurationVar(&cfg.probeTimeout, "probe-timeout", envDurationOr("PROBE_TIMEOUT", 2*time.Second), "per-probe DNS query timeout")
	flag.IntVar(&cfg.failureThreshold, "failure-threshold", envIntOr("FAILURE_THRESHOLD", 3), "consecutive probe failures before withdrawing the /26")
	flag.IntVar(&cfg.successThreshold, "success-threshold", envIntOr("SUCCESS_THRESHOLD", 3), "consecutive probe successes before re-advertising the /26")
	flag.StringVar(&cfg.advertiseName, "advertisement-name", envOr("ADVERTISEMENT_NAME", "sable-dns-anycast-advertisement"), "name of the BGPAdvertisement this guard owns")
	flag.StringVar(&cfg.advertiseNamespace, "advertisement-namespace", envOr("ADVERTISEMENT_NAMESPACE", "metallb-system"), "namespace of the BGPAdvertisement")
	flag.StringVar(&cfg.ipAddressPool, "ip-address-pool", envOr("IP_ADDRESS_POOL", "sable-dns-anycast"), "IPAddressPool the BGPAdvertisement advertises")
	flag.IntVar(&cfg.aggregationLength, "aggregation-length", envIntOr("AGGREGATION_LENGTH", 26), "prefix length the /26 aggregate is advertised at")
	flag.IntVar(&cfg.localPref, "local-pref", envIntOr("LOCAL_PREF", 100), "LOCAL_PREF set on the advertised route")
	// Communities default to NO_EXPORT (65535:65282), matching the
	// BGPAdvertisement this guard replaces (which lived in the metallb app).
	// The COMMUNITIES env var or the --communities flag override the default.
	cfg.communities = splitCommas(envOr("COMMUNITIES", "65535:65282"))
	flag.Func("communities", "BGP communities (comma-separated); overrides COMMUNITIES", func(s string) error {
		cfg.communities = splitCommas(s)
		return nil
	})
	flag.Parse()
	return cfg
}

func main() {
	cfg := loadConfig()
	logger := slog.New(slog.NewTextHandler(os.Stdout, nil))

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()

	restCfg, err := restConfig()
	if err != nil {
		logger.Error("failed to resolve kubernetes config", "error", err)
		os.Exit(1)
	}
	clientset, err := kubernetes.NewForConfig(restCfg)
	if err != nil {
		logger.Error("failed to create kubernetes clientset", "error", err)
		os.Exit(1)
	}
	dyn, err := dynamic.NewForConfig(restCfg)
	if err != nil {
		logger.Error("failed to create dynamic client", "error", err)
		os.Exit(1)
	}

	g := &guard{
		cfg:    cfg,
		client: clientset,
		dyn:    dyn,
		logger: logger,
	}
	// Start from reality: if the advertisement already exists (e.g. it was
	// managed by ArgoCD before this guard took ownership) keep advertising it;
	// otherwise wait for the success threshold before creating it.
	g.advertised = g.advertisementExists(ctx)

	logger.Info("dns-anycast-guard starting",
		"probe", cfg.probeNamespace+"/"+cfg.probeService,
		"advertisement", cfg.advertiseNamespace+"/"+cfg.advertiseName,
		"interval", cfg.probeInterval.String(),
		"failureThreshold", cfg.failureThreshold,
		"successThreshold", cfg.successThreshold,
		"initialAdvertised", g.advertised)

	ticker := time.NewTicker(cfg.probeInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			// Leave the advertisement state as-is on shutdown: the guard is a
			// safety mechanism, not the owner of the "advertise" decision while
			// it is down. A restart re-initializes from the live object.
			logger.Info("shutting down")
			return
		case <-ticker.C:
			g.tick(ctx)
		}
	}
}

type guard struct {
	cfg    config
	client kubernetes.Interface
	dyn    dynamic.Interface
	logger *slog.Logger

	// advertised is the guard's desired advertisement state. reconcile() drives
	// the live object toward it every tick, so the guard also repairs drift (e.g.
	// the object deleted out-of-band while healthy).
	advertised    bool
	failStreak    int
	successStreak int
}

func (g *guard) tick(ctx context.Context) {
	ok, detail := g.probe(ctx)
	if ok {
		g.failStreak = 0
		g.successStreak++
	} else {
		g.successStreak = 0
		g.failStreak++
	}
	g.logger.Info("probe",
		"ok", ok,
		"detail", detail,
		"failStreak", g.failStreak,
		"successStreak", g.successStreak,
		"advertised", g.advertised)

	should := g.advertised
	if ok && g.successStreak >= g.cfg.successThreshold {
		should = true
	}
	if !ok && g.failStreak >= g.cfg.failureThreshold {
		should = false
	}
	if should != g.advertised {
		g.logger.Info("advertisement state transition",
			"from", g.advertised, "to", should, "reason", detail)
		g.advertised = should
	}

	// Reconcile the live object toward the desired state every tick. This is
	// idempotent and also repairs drift.
	if err := g.reconcile(ctx); err != nil {
		g.logger.Error("reconcile failed; will retry next tick", "error", err)
	}
}

// probe reports whether the site-local sable-dns can answer DNS. It never
// probes through the anycast VIP (the other site could answer) or cluster DNS.
func (g *guard) probe(ctx context.Context) (bool, string) {
	eps, err := g.client.CoreV1().Endpoints(g.cfg.probeNamespace).Get(ctx, g.cfg.probeService, metav1.GetOptions{})
	if err != nil {
		return false, fmt.Sprintf("endpoints %s/%s: %v", g.cfg.probeNamespace, g.cfg.probeService, err)
	}

	// Subset.Addresses holds the Ready backend IPs; NotReadyAddresses are excluded.
	var ips []string
	for _, subset := range eps.Subsets {
		for _, addr := range subset.Addresses {
			if addr.IP != "" {
				ips = append(ips, addr.IP)
			}
		}
	}
	if len(ips) == 0 {
		return false, "no ready sable-dns endpoints"
	}

	target := net.JoinHostPort(ips[0], g.cfg.probeDNSPort)
	msg := new(dns.Msg)
	msg.SetQuestion(dns.Fqdn(g.cfg.probeQueryName), dns.TypeA)

	c := &dns.Client{Timeout: g.cfg.probeTimeout}
	resp, _, err := c.Exchange(msg, target)
	if err != nil {
		// No reply (or reply too slow): the listener is not answering. This is the
		// blackhole case the guard exists to catch.
		return false, fmt.Sprintf("dns query %s: %v", target, err)
	}

	// Any valid reply means the listener is alive. We deliberately do not require
	// NOERROR: a SERVFAIL means the fault is upstream (shared forwarders), which
	// withdrawing the /26 cannot fix.
	return true, fmt.Sprintf("dns %s rcode=%s answers=%d", target, dns.RcodeToString[resp.Rcode], len(resp.Answer))
}

// advertisementExists reports whether the BGPAdvertisement is currently present.
func (g *guard) advertisementExists(ctx context.Context) bool {
	_, err := g.dyn.Resource(bgpAdvertisementGVR).Namespace(g.cfg.advertiseNamespace).
		Get(ctx, g.cfg.advertiseName, metav1.GetOptions{})
	switch {
	case err == nil:
		return true
	case apierrors.IsNotFound(err):
		return false
	default:
		g.logger.Warn("could not determine advertisement existence; assuming absent", "error", err)
		return false
	}
}

// reconcile drives the live BGPAdvertisement toward g.advertised. It is called
// every tick and is idempotent.
func (g *guard) reconcile(ctx context.Context) error {
	ri := g.dyn.Resource(bgpAdvertisementGVR).Namespace(g.cfg.advertiseNamespace)

	_, err := ri.Get(ctx, g.cfg.advertiseName, metav1.GetOptions{})
	exists := err == nil
	if err != nil && !apierrors.IsNotFound(err) {
		return fmt.Errorf("get advertisement: %w", err)
	}

	switch {
	case g.advertised && !exists:
		if _, cerr := ri.Create(ctx, g.advertisementObject(), metav1.CreateOptions{}); cerr != nil {
			return fmt.Errorf("create advertisement: %w", cerr)
		}
		g.logger.Info("created BGPAdvertisement; OKD /26 is advertised")
	case !g.advertised && exists:
		if derr := ri.Delete(ctx, g.cfg.advertiseName, metav1.DeleteOptions{}); derr != nil && !apierrors.IsNotFound(derr) {
			return fmt.Errorf("delete advertisement: %w", derr)
		}
		g.logger.Info("deleted BGPAdvertisement; OKD /26 is withdrawn")
	}
	return nil
}

// advertisementObject builds the unstructured BGPAdvertisement. This mirrors the
// spec of the BGPAdvertisement that previously lived in the metallb ArgoCD app
// (components/okd/anycast-adds.yaml), which this guard now owns. See issue #964.
//
// aggregationLength 26 keeps the advertised /26 strictly more specific than the
// UDM's connected 10.101.9.0/24 (so the BGP route wins) and strictly less
// specific than the dc1 Pi's /32 (so the Pi keeps preference while it is up).
// Do not widen it to /24 or shorter: the connected route would then blackhole
// the VIP on a VLAN where no host answers ARP for it.
func (g *guard) advertisementObject() *unstructured.Unstructured {
	pools := []interface{}{g.cfg.ipAddressPool}
	communities := make([]interface{}, len(g.cfg.communities))
	for i, c := range g.cfg.communities {
		communities[i] = c
	}
	return &unstructured.Unstructured{
		Object: map[string]interface{}{
			"apiVersion": "metallb.io/v1beta1",
			"kind":       "BGPAdvertisement",
			"metadata": map[string]interface{}{
				"name":      g.cfg.advertiseName,
				"namespace": g.cfg.advertiseNamespace,
			},
			"spec": map[string]interface{}{
				"ipAddressPools":    pools,
				"aggregationLength": int64(g.cfg.aggregationLength),
				"localPref":         int64(g.cfg.localPref),
				"communities":       communities,
			},
		},
	}
}

func restConfig() (*rest.Config, error) {
	if cfg, err := rest.InClusterConfig(); err == nil {
		return cfg, nil
	}
	// Fallback for local testing outside the cluster.
	kubeconfig := os.Getenv("KUBECONFIG")
	if kubeconfig == "" {
		home, _ := os.UserHomeDir()
		kubeconfig = filepath.Join(home, ".kube", "config")
	}
	return clientcmd.BuildConfigFromFlags("", kubeconfig)
}

func envOr(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func envIntOr(key string, def int) int {
	if v := os.Getenv(key); v != "" {
		var n int
		if _, err := fmt.Sscanf(v, "%d", &n); err == nil {
			return n
		}
	}
	return def
}

func envDurationOr(key string, def time.Duration) time.Duration {
	if v := os.Getenv(key); v != "" {
		if d, err := time.ParseDuration(v); err == nil {
			return d
		}
	}
	return def
}

func splitCommas(s string) []string {
	var out []string
	cur := ""
	for _, r := range s {
		if r == ',' {
			if cur != "" {
				out = append(out, cur)
			}
			cur = ""
			continue
		}
		cur += string(r)
	}
	if cur != "" {
		out = append(out, cur)
	}
	return out
}
