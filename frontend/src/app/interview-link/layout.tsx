import { Suspense } from 'react';

// The page reads useSearchParams(), which needs a Suspense boundary to be prerendered.
export default function Layout({ children }: { children: React.ReactNode }) {
  return <Suspense>{children}</Suspense>;
}
