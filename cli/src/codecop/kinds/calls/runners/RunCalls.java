// CodeCop's call harness for the JVM (JDK only: java.net.http and HttpURLConnection; compiled once with javac into CodeCop's
// cache, no Maven). One JSON request on stdin (flat keys), one JSON line out. The call shape is replayed against CodeCop's
// stand-in server; nothing of the repository is compiled or run.
//
// ops:
//   version
//   client {base, calls, mode: per_call|shared, cafile}      java.net.http.HttpClient built per call or once
//   block  {call: thread_sleep|url_connection, base, call_ms, handlers, heartbeat_ms, mode: before|after}
//          `handlers` CompletableFuture.supplyAsync tasks on the common pool (before) or on their own executor (after);
//          a heartbeat submits a no-op to the common pool every heartbeat_ms and records how late it starts
//   hang   {call: http_client|url_connection, url, timeout_ms}
import java.io.*;
import java.net.*;
import java.net.http.*;
import java.security.KeyStore;
import java.security.cert.*;
import java.time.Duration;
import java.util.*;
import java.util.concurrent.*;
import java.util.regex.*;
import javax.net.ssl.*;

public class RunCalls {
    static Map<String, String> parse(String s) {
        Map<String, String> m = new HashMap<>();
        Matcher x = Pattern.compile("\"([a-z_]+)\"\\s*:\\s*(\"((?:[^\"\\\\]|\\\\.)*)\"|[-0-9.eE]+|true|false|null)").matcher(s);
        while (x.find()) m.put(x.group(1), x.group(3) != null ? x.group(3).replace("\\/", "/").replace("\\\\", "\\") : x.group(2));
        return m;
    }

    static double num(Map<String, String> r, String k, double d) {
        try { return Double.parseDouble(r.get(k)); } catch (Exception e) { return d; }
    }

    static String q(String s) { return "\"" + s.replace("\\", "\\\\").replace("\"", "\\\"") + "\""; }

    static SSLContext ssl(String cafile) throws Exception {
        if (cafile == null || cafile.isEmpty()) return SSLContext.getDefault();
        KeyStore ks = KeyStore.getInstance(KeyStore.getDefaultType());
        ks.load(null, null);
        try (InputStream in = new FileInputStream(cafile)) {
            ks.setCertificateEntry("standin", CertificateFactory.getInstance("X.509").generateCertificate(in));
        }
        TrustManagerFactory tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        tmf.init(ks);
        SSLContext c = SSLContext.getInstance("TLS");
        c.init(null, tmf.getTrustManagers(), null);
        return c;
    }

    static long fnv(long h, byte[] b) { for (byte x : b) h = (h ^ (x & 0xff)) * 1099511628211L; return h; }

    static String client(Map<String, String> r) throws Exception {
        int n = (int) num(r, "calls", 10);
        boolean shared = "shared".equals(r.get("mode"));
        SSLContext ctx = ssl(r.get("cafile"));
        HttpClient one = shared ? HttpClient.newBuilder().sslContext(ctx).build() : null;
        long h = 1469598103934665603L;
        StringBuilder per = new StringBuilder();
        long t0 = System.nanoTime();
        for (int i = 0; i < n; i++) {
            long t = System.nanoTime();
            HttpClient c = one != null ? one : HttpClient.newBuilder().sslContext(ctx).build();
            HttpResponse<byte[]> resp = c.send(HttpRequest.newBuilder(URI.create(r.get("base") + "/k" + i)).build(), HttpResponse.BodyHandlers.ofByteArray());
            h = fnv(h, resp.body());
            per.append(i == 0 ? "" : ",").append((System.nanoTime() - t) / 1e6);
        }
        double total = (System.nanoTime() - t0) / 1e6;
        return "{\"ms_per_call\":" + (total / n) + ",\"per_call_ms\":[" + per + "],\"hash\":" + q(Long.toHexString(h)) + "}";
    }

    static String blockingCall(String call, String base, double callMs, int i) throws Exception {
        if ("url_connection".equals(call)) {
            HttpURLConnection c = (HttpURLConnection) URI.create(base + "/h" + i).toURL().openConnection();
            try (InputStream in = c.getInputStream()) { return Long.toHexString(fnv(1469598103934665603L, in.readAllBytes())); }
        }
        Thread.sleep((long) callMs);
        return "slept" + i;
    }

    static String block(Map<String, String> r) throws Exception {
        String call = r.get("call"), base = r.get("base");
        double callMs = num(r, "call_ms", 50), beat = num(r, "heartbeat_ms", 5);
        int handlers = (int) num(r, "handlers", 20);
        boolean before = "before".equals(r.get("mode"));
        ExecutorService own = Executors.newFixedThreadPool(handlers);
        List<double[]> late = Collections.synchronizedList(new ArrayList<>());
        long t0 = System.nanoTime();
        ScheduledExecutorService sched = Executors.newSingleThreadScheduledExecutor();
        sched.scheduleAtFixedRate(() -> {
            long sub = System.nanoTime();
            CompletableFuture.runAsync(() -> late.add(new double[]{(sub - t0) / 1e6, (System.nanoTime() - sub) / 1e6}));
        }, 0, (long) (beat * 1000), TimeUnit.MICROSECONDS);
        Thread.sleep((long) Math.max(20, 4 * beat));
        long ts = System.nanoTime();
        List<CompletableFuture<String>> fs = new ArrayList<>();
        double[][] spans = new double[handlers][3];
        for (int i = 0; i < handlers; i++) {
            final int k = i;
            java.util.function.Supplier<String> task = () -> {
                long s = System.nanoTime();
                try {
                    String o = blockingCall(call, base, callMs, k);
                    spans[k] = new double[]{k, (s - t0) / 1e6, (System.nanoTime() - t0) / 1e6};
                    return o;
                } catch (Exception e) { return "error"; }
            };
            fs.add(before ? CompletableFuture.supplyAsync(task) : CompletableFuture.supplyAsync(task, own));
        }
        StringBuilder outs = new StringBuilder();
        for (CompletableFuture<String> f : fs) outs.append(f.get()).append('|');
        double wall = (System.nanoTime() - ts) / 1e6;
        Thread.sleep((long) Math.max(20, 4 * beat));
        sched.shutdownNow();
        own.shutdownNow();
        double stall = 0;
        StringBuilder st = new StringBuilder();
        int ns = 0;
        synchronized (late) {
            for (double[] x : late) {
                stall = Math.max(stall, x[1]);
                if (x[1] > 2 * beat && ns < 64) { st.append(ns++ == 0 ? "" : ",").append("[").append(x[0]).append(",").append(x[1]).append("]"); }
            }
        }
        StringBuilder sp = new StringBuilder();
        for (int i = 0; i < Math.min(handlers, 64); i++)
            sp.append(i == 0 ? "" : ",").append("[").append((int) spans[i][0]).append(",").append(spans[i][1]).append(",").append(spans[i][2]).append("]");
        return "{\"wall_ms\":" + wall + ",\"stall_ms\":" + stall + ",\"beats\":" + late.size() + ",\"start_ms\":" + (ts - t0) / 1e6
                + ",\"stalls\":[" + st + "],\"spans\":[" + sp + "],\"hash\":" + q(Long.toHexString(fnv(1469598103934665603L, outs.toString().getBytes()))) + "}";
    }

    static String hang(Map<String, String> r) {
        double to = num(r, "timeout_ms", 0);
        long t = System.nanoTime();
        String err = "returned";
        try {
            if ("url_connection".equals(r.get("call"))) {
                HttpURLConnection c = (HttpURLConnection) URI.create(r.get("url")).toURL().openConnection();
                if (to > 0) { c.setConnectTimeout((int) to); c.setReadTimeout((int) to); }
                c.getInputStream().close();
            } else {
                HttpRequest.Builder b = HttpRequest.newBuilder(URI.create(r.get("url")));
                if (to > 0) b = b.timeout(Duration.ofMillis((long) to));
                HttpClient.newHttpClient().send(b.build(), HttpResponse.BodyHandlers.discarding());
            }
        } catch (Exception e) { err = e.getClass().getSimpleName(); }
        return "{\"returned\":true,\"seconds\":" + (System.nanoTime() - t) / 1e9 + ",\"error\":" + q(err) + "}";
    }

    public static void main(String[] a) throws Exception {
        Map<String, String> r = parse(new String(System.in.readAllBytes()));
        String op = r.getOrDefault("op", "");
        String out;
        try {
            switch (op) {
                case "version": out = "{\"java\":" + q(System.getProperty("java.version")) + ",\"common_pool\":" + ForkJoinPool.getCommonPoolParallelism() + "}"; break;
                case "client": out = client(r); break;
                case "block": out = block(r); break;
                case "hang": out = hang(r); break;
                default: out = "{\"error\":\"unknown op\"}";
            }
        } catch (Exception e) { out = "{\"error\":" + q(String.valueOf(e)) + "}"; }
        System.out.println(out);
        System.out.flush();
        System.exit(0);
    }
}
