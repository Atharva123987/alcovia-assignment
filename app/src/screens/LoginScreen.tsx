import { useState } from "react";
import { Button, StyleSheet, Text, TextInput, View } from "react-native";

// DEV-ONLY stand-in for real sign-in (out of scope for v1): the student id is typed in. The first successful
// "login" calls POST /api/app/first-login, which is what stops the install reminders on the server.
export default function LoginScreen({ onLogin, busy, error }: { onLogin: (id: string) => void; busy: boolean; error: string | null }) {
  const [id, setId] = useState("");
  return (
    <View style={s.box}>
      <Text style={s.h1}>Welcome to Alcovia</Text>
      <Text style={s.hint}>Dev login: paste your student id</Text>
      <TextInput style={s.input} value={id} onChangeText={setId} autoCapitalize="none" autoCorrect={false} placeholder="student id" />
      {error ? <Text style={s.err}>{error}</Text> : null}
      <Button title={busy ? "Signing in..." : "Continue"} disabled={busy || id.trim().length === 0} onPress={() => onLogin(id.trim())} />
    </View>
  );
}

const s = StyleSheet.create({
  box: { padding: 24, gap: 12 },
  h1: { fontSize: 24, fontWeight: "700" },
  hint: { color: "#555" },
  input: { borderWidth: 1, borderColor: "#bbb", borderRadius: 8, padding: 10 },
  err: { color: "#b00020" },
});
