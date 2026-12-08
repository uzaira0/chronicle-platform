import com.fasterxml.jackson.databind.DeserializationFeature;
import com.openlattice.chronicle.android.ChronicleData;
import com.openlattice.chronicle.android.ChronicleUsageEvent;
import com.openlattice.chronicle.configuration.JacksonSecurityConfig;
import java.nio.file.Path;

class AndroidUsageWireContract {
    public static void main(String[] args) throws Exception {
        var mapper = new JacksonSecurityConfig().secureObjectMapper();
        if (!mapper.isEnabled(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES)) {
            throw new AssertionError("The server's usage decoder must reject unknown properties");
        }
        var rows = mapper.readValue(Path.of(args[0]).toFile(), ChronicleData.class);
        if (rows.isEmpty() || rows.stream().anyMatch(row -> !(row instanceof ChronicleUsageEvent))) {
            throw new AssertionError("Expected a nonempty request of ChronicleUsageEvent rows");
        }
        System.out.println("Server usage contract decoded " + rows.size() + " Android usage events");
    }
}
