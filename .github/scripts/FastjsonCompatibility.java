import com.alibaba.fastjson.JSON;
import com.alibaba.fastjson.JSONObject;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.Arrays;
import java.util.Date;
import java.util.List;

public final class FastjsonCompatibility {
    public static final class Event {
        public long userId;
        public String event;
        public Date occurredAt;
        public Details details;
        public List<String> tags;
    }

    public static final class Details {
        public long referenceId;
        public BigDecimal amount;
        public boolean active;
        public String optional;
    }

    private static void require(boolean condition) {
        if (!condition) {
            throw new IllegalStateException("Compatibility assertion failed");
        }
    }

    private static Event fixture(String service) {
        Event event = new Event();
        event.userId = 9007199254740993L;
        switch (service) {
            case "app": event.event = "app-session"; break;
            case "game": event.event = "game-progress"; break;
            case "activity": event.event = "activity-progress"; break;
            case "chatbot": event.event = "conversation-message"; break;
            case "admin": event.event = "configuration-entry"; break;
            default: throw new IllegalArgumentException("Unexpected fixture service");
        }
        event.occurredAt = new Date(1735689600123L);
        if ("chatbot".equals(service)) {
            event.tags = Arrays.asList("synthetic message", "你好", "line\nbreak");
        } else if ("admin".equals(service)) {
            event.tags = Arrays.asList("synthetic label", "配置", "section \"example\"");
        } else {
            event.tags = Arrays.asList("fixture", "测试", "line\nbreak");
        }
        event.details = new Details();
        event.details.referenceId = Long.MAX_VALUE - 11;
        event.details.amount = new BigDecimal("1.250");
        event.details.active = true;
        return event;
    }

    private static void validate(Event expected, Event actual) {
        require(actual != null && actual.details != null);
        require(actual.userId == expected.userId && actual.event.equals(expected.event));
        require(actual.occurredAt.equals(expected.occurredAt) && actual.tags.equals(expected.tags));
        require(actual.details.referenceId == expected.details.referenceId);
        require(actual.details.amount.equals(expected.details.amount) && actual.details.active);
        require(actual.details.optional == null);
    }

    public static void main(String[] args) throws Exception {
        require(args.length == 5 && "1.8".equals(System.getProperty("java.specification.version")));
        Path fixtureDir = Paths.get("/assay");
        Path loaded = Paths.get(JSON.class.getProtectionDomain().getCodeSource().getLocation().toURI());
        require(loaded.equals(fixtureDir.resolve(args[0] + ".jar")));
        Event expected = fixture(args[2]);
        String wire = "write".equals(args[1]) ? JSON.toJSONString(expected) :
            new String(Files.readAllBytes(fixtureDir.resolve(args[3])), StandardCharsets.UTF_8);
        JSONObject envelope = JSON.parseObject(wire);
        require(envelope.get("userId") instanceof Long);
        require(envelope.getLongValue("userId") == expected.userId);
        require(envelope.getJSONObject("details").getLongValue("referenceId") == expected.details.referenceId);
        Event actual = JSON.parseObject(wire, Event.class);
        validate(expected, actual);
        String output = "write".equals(args[1]) ? wire : JSON.toJSONString(actual);
        Files.write(fixtureDir.resolve(args[4]), output.getBytes(StandardCharsets.UTF_8));
    }
}
