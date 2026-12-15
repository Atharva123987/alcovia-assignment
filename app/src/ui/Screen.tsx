import type { ReactNode } from "react";
import { KeyboardAvoidingView, Platform, SafeAreaView, ScrollView, StatusBar, StyleSheet, View } from "react-native";
import { colors, MAX_WIDTH, space } from "./theme";

/** App chrome: tinted background, centred phone-width column, scrolling body and an optional pinned footer (CTA). */
export default function Screen({ children, footer }: { children: ReactNode; footer?: ReactNode }) {
  return (
    <SafeAreaView style={s.root}>
      <StatusBar barStyle="dark-content" backgroundColor={colors.bg} />
      <KeyboardAvoidingView style={s.root} behavior={Platform.OS === "ios" ? "padding" : undefined}>
        <View style={s.col}>
          <ScrollView contentContainerStyle={s.body} keyboardShouldPersistTaps="handled">{children}</ScrollView>
          {footer ? <View style={s.footer}>{footer}</View> : null}
        </View>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const s = StyleSheet.create({
  root: { flex: 1, backgroundColor: colors.bg },
  col: { flex: 1, width: "100%", maxWidth: MAX_WIDTH, alignSelf: "center" },
  body: { flexGrow: 1, padding: space.lg, gap: space.md },
  footer: { padding: space.lg, paddingTop: space.sm, gap: space.xs },
});
