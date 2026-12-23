/**
 * Small guards around Sentry's environment configuration.
 *
 * Windows users often run a local proxy client that exports
 * `HTTPS_PROXY=127.0.0.1:10808` without a scheme. Sentry's HTTP transport
 * hands that value straight to `new URL()`, which throws `ERR_INVALID_URL`
 * during `Sentry.init` and crashes the Next.js dev server. Normalising the
 * value to a full URL keeps telemetry working (same fix as
 * `config/settings.py` on the Django side).
 */

const PROXY_KEYS = [
	"HTTP_PROXY",
	"HTTPS_PROXY",
	"ALL_PROXY",
	"http_proxy",
	"https_proxy",
	"all_proxy",
] as const;

export function normalizeProxyEnv(): void {
	if (typeof process === "undefined" || !process.env) {
		return;
	}

	for (const key of PROXY_KEYS) {
		const value = (process.env[key] || "").trim();
		if (value && !value.includes("://")) {
			process.env[key] = `http://${value}`;
		}
	}
}

export function getSentryDsn(): string | null {
	const raw = (process.env.NEXT_PUBLIC_SENTRY_DSN || "").trim();
	if (!raw) {
		return null;
	}

	try {
		const parsed = new URL(raw);
		if (
			!parsed.protocol.startsWith("http") ||
			!parsed.host ||
			!parsed.username
		) {
			return null;
		}
		return raw;
	} catch {
		return null;
	}
}
