import { useState } from "react";
import { StyleSheet, Text, TextInput, View } from "react-native";
import { Card, ErrorBanner, PrimaryButton } from "../ui/components";
import Screen from "../ui/Screen";
import { colors, radius, space } from "../ui/theme";

// DEV-ONLY stand-in for real sign-in (out of scope for v1): the student id is typed in. The first successful
// "login" calls POST /api/app/first-login, which is what stops the install reminders on the server.
export default function LoginScreen({ onLogin, busy, error }: { onLogin: (id: string) => void; busy: boolean; error: string | null }) {
  const [id, setId] = useState("");
  const [focus, setFocus] = useState(false);
  return (
    <Screen>
      <View style={s.hero}>
        <View style={s.logo}><Text style={s.logoText}>A</Text></View>
        <Text style={s.brand}>Alcovia</Text>
        <Text style={s.tag}>Learn your way. Let&apos;s set up your plan.</Text>
      </View>
      <Card style={s.card}>
        <Text style={s.h1}>Welcome 👋</Text>
        <Text style={s.hint}>Dev login: paste your student id</Text>
        <TextInput style={[s.input, focus && s.inputFocus]} value={id} onChangeText={setId} autoCapitalize="none" autoCorrect={false}
          placeholder="student id" placeholderTextColor={colors.muted} onFocus={() => setFocus(true)} onBlur={() => setFocus(false)} returnKeyType="go"
          onSubmitEditing={() => { if (!busy && id.trim()) onLogin(id.trim()); }} />
        {error ? <ErrorBanner message={error} /> : null}
        <PrimaryButton title={busy ? "Signing in..." : "Continue"} busy={busy} disabled={id.trim().length === 0} onPress={() => onLogin(id.trim())} />
      </Card>
    </Screen>
  );
}

const s = StyleSheet.create({
  hero: { alignItems: "center", paddingVertical: space.xl, gap: space.sm },
  logo: { width: 72, height: 72, borderRadius: 22, backgroundColor: colors.primary, alignItems: "center", justifyContent: "center" },
  logoText: { color: "#fff", fontSize: 38, fontWeight: "800" },
  brand: { fontSize: 30, fontWeight: "800", color: colors.text },
  tag: { color: colors.muted, fontSize: 15, textAlign: "center" },
  card: { gap: space.md },
  h1: { fontSize: 22, fontWeight: "800", color: colors.text },
  hint: { color: colors.muted, fontSize: 14 },
  input: { borderWidth: 2, borderColor: colors.border, borderRadius: radius.md, paddingVertical: 14, paddingHorizontal: space.md, fontSize: 16, color: colors.text, backgroundColor: colors.bg },
  inputFocus: { borderColor: colors.primary, backgroundColor: "#fff" },
});
