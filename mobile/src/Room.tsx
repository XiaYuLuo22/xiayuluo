import { Image, Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';
import type { VoiceController } from './voice';

type ConnectionState = 'checking' | 'unpaired' | 'offline' | 'online';

type RoomProps = {
  connection: ConnectionState;
  voice: VoiceController;
  greeting: string | null;
  pendingTasks: number;
  replying: boolean;
  speaking: boolean;
  onChat(): void;
  onDevices(): void;
  onMemory(): void;
  onTasks(): void;
  onStartVoice?(): void;
  onStopVoice(): void;
  onStopSpeech(): void;
  onStopReply(): void;
};

const connectionLabels = {
  checking: '正在读取连接', unpaired: '尚未配对电脑', offline: '电脑未连接', online: '已连接电脑',
};

const roomImage = require('../assets/xiayuluo-room.webp');

export function Room({ connection, voice, greeting, pendingTasks, replying, speaking,
  onChat, onDevices, onMemory, onTasks, onStartVoice, onStopVoice, onStopSpeech, onStopReply }: RoomProps) {
  const voiceActive = voice.status.running || voice.busy;
  const voiceAction = voiceActive ? '停止监听' : onStartVoice ? '开启语音' : connection === 'unpaired' ? '连接电脑' : '语音设置';

  return <ScrollView contentContainerStyle={styles.room}>
    <View style={styles.stage}>
      <View style={styles.artFrame}>
        <Image source={roomImage} accessible accessibilityLabel="雨夜窗边戴小鱼吊牌的黑猫" style={styles.art} resizeMode="cover" />
      </View>
      <View style={styles.stageCopy}>
        <View style={styles.presence} accessibilityLiveRegion="polite">
          <View style={[styles.dot, connection === 'online' && styles.activeDot]} />
          <Text style={styles.presenceText}>{connectionLabels[connection]}</Text>
        </View>
        <Text style={styles.title} accessibilityRole="header">夏鱼洛</Text>
        {!!greeting && <Text accessibilityLiveRegion="polite" style={styles.greeting}>{greeting}</Text>}
        <View style={styles.actions}>
          <Pressable accessibilityRole="button" style={styles.primary} onPress={voiceActive ? onStopVoice : onStartVoice ?? onDevices}>
            <Text style={styles.primaryText}>{voiceAction}</Text>
          </Pressable>
          <Pressable accessibilityRole="button" style={styles.secondary} onPress={onChat}>
            <Text style={styles.secondaryText}>文字聊天 <Text accessible={false}>↗</Text></Text>
          </Pressable>
          {replying && <Pressable accessibilityRole="button" style={styles.secondary} onPress={onStopReply}>
            <Text style={styles.secondaryText}>停止回复</Text>
          </Pressable>}
        </View>
      </View>
    </View>
    <View style={styles.status}>
      <View style={styles.statusCopy}>
        <Text style={styles.statusTitle}>麦克风</Text>
        <Text style={styles.statusText} accessibilityLiveRegion="polite">{voice.status.message}</Text>
      </View>
      {speaking && <Pressable accessibilityRole="button" onPress={onStopSpeech} style={styles.stopSpeech}>
        <Text style={styles.stopSpeechText}>停止朗读</Text>
      </Pressable>}
    </View>
    <View style={styles.shortcuts}>
      <Shortcut icon="▦" title="记忆" onPress={onMemory} />
      <Shortcut icon="✓" title="任务" detail={connection === 'online' && pendingTasks > 0 ? `${pendingTasks} 项待确认` : undefined} onPress={onTasks} />
      <Shortcut icon="⌁" title="设备" onPress={onDevices} />
    </View>
  </ScrollView>;
}

function Shortcut({ icon, title, detail, onPress }: { icon: string; title: string; detail?: string; onPress(): void }) {
  return <Pressable accessibilityRole="button" onPress={onPress} style={styles.shortcut}>
    <Text accessible={false} style={styles.shortcutIcon}>{icon}</Text>
    <Text style={styles.shortcutTitle}>{title}</Text>
    {!!detail && <Text style={styles.shortcutDetail}>{detail}</Text>}
  </Pressable>;
}

const styles = StyleSheet.create({
  room: { paddingHorizontal: 16, paddingTop: 6, paddingBottom: 22, gap: 12, width: '100%', maxWidth: 660, alignSelf: 'center' },
  stage: { overflow: 'hidden', borderRadius: 20, backgroundColor: '#102e39' },
  artFrame: { width: '100%', aspectRatio: 1.52, overflow: 'hidden' },
  art: { position: 'absolute', top: 0, left: 0, width: '100%', height: '100%' },
  stageCopy: { padding: 19, paddingTop: 16 },
  presence: { alignSelf: 'flex-start', flexDirection: 'row', alignItems: 'center', gap: 7, borderRadius: 20,
    borderWidth: 1, borderColor: '#ffffff48', paddingHorizontal: 9, paddingVertical: 5 },
  presenceText: { color: '#e8f5ec', fontSize: 11 },
  dot: { width: 6, height: 6, borderRadius: 3, backgroundColor: '#a2aeb0' },
  activeDot: { backgroundColor: '#93e4be' },
  title: { color: '#f0faf3', fontSize: 38, letterSpacing: 3, fontWeight: '600', marginVertical: 8 },
  greeting: { color: '#c7dfd8', fontSize: 13, lineHeight: 21, marginBottom: 11 },
  actions: { gap: 8, flexDirection: 'row', flexWrap: 'wrap' },
  primary: { backgroundColor: '#cdf0de', borderRadius: 9, minHeight: 44, justifyContent: 'center', paddingHorizontal: 12 },
  primaryText: { color: '#16372e', fontWeight: '600', fontSize: 13 },
  secondary: { borderWidth: 1, borderColor: '#ffffff56', borderRadius: 9, minHeight: 44, justifyContent: 'center', paddingHorizontal: 12 },
  secondaryText: { color: '#eef7f3', fontSize: 13 },
  status: { flexDirection: 'row', alignItems: 'center', gap: 8, padding: 14, borderRadius: 13,
    borderWidth: 1, borderColor: '#e1ebe5', backgroundColor: '#ffffff' },
  statusCopy: { flex: 1 },
  statusTitle: { color: '#29463d', fontSize: 13, fontWeight: '600' },
  statusText: { color: '#546d64', fontSize: 12, lineHeight: 19, marginTop: 4 },
  stopSpeech: { minHeight: 44, justifyContent: 'center', paddingLeft: 6 },
  stopSpeechText: { color: '#25725a', fontSize: 12, fontWeight: '600' },
  shortcuts: { flexDirection: 'row', gap: 8 },
  shortcut: { flex: 1, minHeight: 66, borderWidth: 1, borderColor: '#e1ebe5', borderRadius: 12, padding: 10, backgroundColor: '#ffffff' },
  shortcutIcon: { fontSize: 18, color: '#34836a' },
  shortcutTitle: { marginTop: 4, color: '#29463d', fontSize: 12, fontWeight: '600' },
  shortcutDetail: { color: '#377661', fontSize: 10, marginTop: 4 },
});
