import localFont from "next/font/local";

// Goeist Sans with the Roundness axis, as in Allo: set
// `font-variation-settings: "ROND" 0-100` (0 Sharp, 50 Soft (default), 100 Round).
export const GoeistSansRond = localFont({
  src: [
    {
      path: "../assets/goeist-sans/Goeist-Rond-Variable.woff2",
      weight: "100 900",
      style: "normal",
    },
    {
      path: "../assets/goeist-sans/Goeist-Italic-Rond-Variable.woff2",
      weight: "100 900",
      style: "italic",
    },
  ],
  variable: "--font-goeist-sans",
  fallback: [
    "ui-sans-serif",
    "system-ui",
    "-apple-system",
    "BlinkMacSystemFont",
    "Segoe UI",
    "Roboto",
    "sans-serif",
  ],
});
