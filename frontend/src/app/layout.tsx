import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import Link from "next/link";
import "./globals.css";

const geistSans = Geist({ variable: "--font-geist-sans", subsets: ["latin"] });
const geistMono = Geist_Mono({ variable: "--font-geist-mono", subsets: ["latin"] });

export const metadata: Metadata = {
  title: "TraceLore: why does this code exist?",
  description:
    "Select lines in a GitHub repository and get the reason they exist, with every claim cited " +
    "to a commit, pull request, review comment or issue.",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className={`${geistSans.variable} ${geistMono.variable} h-full antialiased`}>
      <body className="flex min-h-full flex-col font-sans">
        <header className="border-b border-slate-200 bg-white">
          <div className="mx-auto flex h-12 max-w-[1600px] items-center gap-3 px-4">
            <Link href="/" className="font-semibold tracking-tight">
              Trace<span className="text-indigo-600">Lore</span>
            </Link>
            <span className="text-sm text-slate-500">why does this code exist?</span>
          </div>
        </header>
        {children}
      </body>
    </html>
  );
}
