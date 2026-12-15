import type { ReactNode } from "react";
import { ActivityIndicator, Pressable, StyleSheet, Text, View, type StyleProp, type ViewStyle } from "react-native";
import { colors, radius, shadow, space } from "./theme";

/** Full-width pill button. Disabled and busy states are visibly different. */
export function PrimaryButton({ title, onPress, disabled, busy }: { title: string; onPress: () => void; disabled?: boolean; busy?: boolean }) {
  const off = disabled || busy;
  return (
    <Pressable accessibilityRole="button" accessibilityState={{ disabled: !!off }} disabled={off} onPress={onPress}
      style={({ pressed }) => [s.btn, off && s.btnOff, pressed && !off && s.btnPressed]}>
      {busy ? <ActivityIndicator color="#fff" /> : null}
      <Text style={s.btnText}>{title}</Text>
    </Pressable>
  );
}

export function TextButton({ title, onPress, disabled }: { title: string; onPress: () => void; disabled?: boolean }) {
  return (
    <Pressable accessibilityRole="button" disabled={disabled} onPress={onPress} style={({ pressed }) => [s.link, pressed && { opacity: 0.6 }, disabled && { opacity: 0.4 }]}>
      <Text style={s.linkText}>{title}</Text>
    </Pressable>
  );
}

export function Card({ children, style }: { children: ReactNode; style?: StyleProp<ViewStyle> }) {
  return <View style={[s.card, style]}>{children}</View>;
}

/** Thin progress bar; `fraction` is 0..1. */
export function ProgressBar({ fraction }: { fraction: number }) {
  const pct = `${Math.round(Math.max(0, Math.min(1, fraction)) * 100)}%` as `${number}%`;
  return (
    <View style={s.track} accessibilityRole="progressbar">
      <View style={[s.fill, { width: pct }]} />
    </View>
  );
}

/** Selectable answer row: radio circle for single choice, rounded square with a tick for multi choice. */
export function OptionCard({ label, selected, multi, onPress }: { label: string; selected: boolean; multi: boolean; onPress: () => void }) {
  return (
    <Pressable accessibilityRole={multi ? "checkbox" : "radio"} accessibilityState={{ checked: selected }} onPress={onPress}
      style={({ pressed }) => [s.opt, selected && s.optOn, pressed && { opacity: 0.85 }]}>
      <View style={[s.mark, multi ? s.markSquare : s.markRound, selected && s.markOn]}>
        {selected ? (multi ? <Text style={s.tick}>✓</Text> : <View style={s.dot} />) : null}
      </View>
      <Text style={[s.optText, selected && s.optTextOn]}>{label}</Text>
    </Pressable>
  );
}

export function ErrorBanner({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <View style={s.err} accessibilityRole="alert">
      <Text style={s.errText}>{message}</Text>
      {onRetry ? <TextButton title="Retry" onPress={onRetry} /> : null}
    </View>
  );
}

const s = StyleSheet.create({
  btn: { flexDirection: "row", gap: space.sm, alignItems: "center", justifyContent: "center", backgroundColor: colors.primary, borderRadius: radius.pill, paddingVertical: 16, ...shadow },
  btnOff: { backgroundColor: colors.disabled, shadowOpacity: 0 },
  btnPressed: { transform: [{ scale: 0.98 }], opacity: 0.92 },
  btnText: { color: "#fff", fontSize: 17, fontWeight: "700" },
  link: { alignItems: "center", paddingVertical: space.sm, paddingHorizontal: space.md },
  linkText: { color: colors.primary, fontSize: 15, fontWeight: "600" },
  card: { backgroundColor: colors.surface, borderRadius: radius.lg, padding: space.lg, ...shadow },
  track: { height: 8, borderRadius: radius.pill, backgroundColor: colors.primarySoft, overflow: "hidden" },
  fill: { height: 8, borderRadius: radius.pill, backgroundColor: colors.primary },
  opt: { flexDirection: "row", alignItems: "center", gap: space.md, backgroundColor: colors.surface, borderWidth: 2, borderColor: colors.border, borderRadius: radius.md, paddingVertical: 16, paddingHorizontal: space.md },
  optOn: { borderColor: colors.primary, backgroundColor: colors.primarySoft },
  optText: { flex: 1, fontSize: 16, color: colors.text },
  optTextOn: { fontWeight: "700" },
  mark: { width: 24, height: 24, borderWidth: 2, borderColor: colors.border, alignItems: "center", justifyContent: "center", backgroundColor: colors.surface },
  markRound: { borderRadius: 12 },
  markSquare: { borderRadius: 7 },
  markOn: { borderColor: colors.primary, backgroundColor: colors.primary },
  dot: { width: 8, height: 8, borderRadius: 4, backgroundColor: "#fff" },
  tick: { color: "#fff", fontSize: 14, fontWeight: "800", lineHeight: 16 },
  err: { backgroundColor: colors.dangerSoft, borderRadius: radius.sm, padding: space.md, gap: 2 },
  errText: { color: colors.danger, fontSize: 14, fontWeight: "600" },
});
