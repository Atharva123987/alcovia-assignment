// Design tokens: one place for color, spacing and type so every screen looks consistent.
export const colors = {
  bg: "#F6F5FF",
  surface: "#FFFFFF",
  primary: "#5B4BFF",
  primarySoft: "#ECE9FF",
  text: "#14123A",
  muted: "#6B6A8A",
  border: "#E1DFF3",
  danger: "#C62A47",
  dangerSoft: "#FDECEF",
  success: "#1F9D6B",
  disabled: "#C9C5F5",
};
export const radius = { sm: 12, md: 16, lg: 24, pill: 999 };
export const space = { xs: 6, sm: 10, md: 16, lg: 24, xl: 32 };
export const shadow = {
  shadowColor: "#2B1FA8",
  shadowOpacity: 0.08,
  shadowRadius: 14,
  shadowOffset: { width: 0, height: 6 },
  elevation: 3,
} as const;
// Content never gets wider than a phone, so the Expo web preview still looks like an app.
export const MAX_WIDTH = 480;
