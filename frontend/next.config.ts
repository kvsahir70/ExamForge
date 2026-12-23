import type { NextConfig } from "next";

const backend = (process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000").replace(/\/$/, "");

const nextConfig: NextConfig = {
  async rewrites() {
    return /^https?:\/\//.test(backend)
      ? [{ source: "/api/:path*", destination: backend + "/api/:path*" }]
      : [];
  },
};

export default nextConfig;
