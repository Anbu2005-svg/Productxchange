"use client";

import { useEffect } from "react";
import { clearLegacyTokens } from "@/lib/api";

export default function ServiceWorkerRegistrar() {
  useEffect(() => {
    clearLegacyTokens();
    if ("serviceWorker" in navigator && window.location.protocol.startsWith("http")) {
      const register = () => {
        navigator.serviceWorker
          .register("/sw.js")
          .then((reg) => {
            reg.update();
          })
          .catch(() => {});
      };
      if (document.readyState === "complete") {
        register();
      } else {
        window.addEventListener("load", register, { once: true });
      }
    }
  }, []);

  return null;
}
