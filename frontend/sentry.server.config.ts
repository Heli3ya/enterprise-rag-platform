import * as Sentry from "@sentry/nextjs";
import { getSentryDsn, normalizeProxyEnv } from "./lib/sentry";

normalizeProxyEnv();

const sentryDsn = getSentryDsn();

if (sentryDsn) {
	try {
		Sentry.init({
			dsn: sentryDsn,
			environment: process.env.NODE_ENV,
			tracesSampleRate: process.env.NODE_ENV === "development" ? 1.0 : 0.1,
		});
	} catch (error) {
		// Telemetry must never take the app down (bad proxy/DSN in dev).
		console.warn("Sentry server init skipped:", error);
	}
}
