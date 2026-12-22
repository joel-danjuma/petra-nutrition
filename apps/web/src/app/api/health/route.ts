import { NextResponse } from 'next/server';

export const dynamic = 'force-dynamic';

/** The container health check. Says the web server is up, nothing more. */
export function GET() {
  return NextResponse.json({ status: 'healthy' });
}
