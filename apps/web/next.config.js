const path = require('path');

/** @type {import('next').NextConfig} */
const nextConfig = {
  // A self-contained server for docker/Dockerfile.web. Tracing starts at the
  // repository root because the shared packages live outside apps/web.
  output: 'standalone',
  experimental: {
    outputFileTracingRoot: path.join(__dirname, '../../'),
  },
  images: {
    remotePatterns: [
      {
        protocol: 'https',
        hostname: '**',
      },
    ],
  },
  env: {
    NEXT_PUBLIC_API_URL: process.env.NEXT_PUBLIC_API_URL || 'http://localhost:3001/api',
    NEXT_PUBLIC_WEB_URL: process.env.NEXT_PUBLIC_WEB_URL || 'http://localhost:3000',
  },
  transpilePackages: [
    '@petra/shared',
    '@petra/food-measures',
    // The chat payload types and the SSE frame decoder.
    '@petra/agent-contract',
  ],
  async redirects() {
    return [
      // The redesign renamed Features to Platform. Permanent, so search
      // engines and old links move over.
      { source: '/features', destination: '/platform', permanent: true },
    ];
  },
};

module.exports = nextConfig;
