import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Shared Scheduler Demo — Google Calendar",
  description:
    "Manual shared Google Calendar scheduling UI with real-time conflict detection and same-day alternatives.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
