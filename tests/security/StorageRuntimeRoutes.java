// From the platform root, use JDK 25 and only the installed distribution:
// java -Dlog4j2.configurationFile=chronicle-api/src/test/resources/log4j2.properties \
//   -cp '.../build/install/chronicle-server/lib/*' tests/security/StorageRuntimeRoutes.java
// This resolves Spring mappings and checks packaged resources without connecting to a database.
import com.fasterxml.jackson.databind.ObjectMapper;
import com.openlattice.chronicle.controllers.MobileReminderController;
import com.openlattice.chronicle.controllers.StudyV4Controller;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HashSet;
import java.util.HexFormat;
import java.util.List;
import java.util.Set;
import java.util.TreeSet;
import java.util.jar.JarFile;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.servlet.mvc.method.annotation.RequestMappingHandlerMapping;

class StorageRuntimeRoutes extends RequestMappingHandlerMapping {
    static final String BASE = "/chronicle/v4/study/{studyId}/participant/{participantId}";
    record Route(String verb, String path, String media, boolean restore) {
        Route(String verb, String path, String media) {
            this(verb, path, media, false);
        }
    }
    final HashMap<Route, String> handlers = new HashMap<>();

    static void require(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }

    void inspect(Class<?> controller) {
        require(controller.isAnnotationPresent(RestController.class), "Missing REST controller " + controller);
        for (var method : controller.getMethods()) {
            var mapping = getMappingForMethod(method, controller);
            if (mapping == null) continue;
            var types = new HashSet<String>();
            mapping.getConsumesCondition().getConsumableMediaTypes().forEach(type -> types.add(type.toString()));
            if (types.isEmpty()) types.add("");
            for (var path : mapping.getPatternValues()) {
                // The production servlet removes /chronicle before MVC dispatch.
                if (!path.startsWith("/v4/")) continue;
                var headers = mapping.getHeadersCondition().getExpressions();
                if (!headers.isEmpty()) {
                    var header = headers.iterator().next();
                    require(headers.size() == 1 && !header.isNegated()
                            && "X-Chronicle-Decision-Receipt".equalsIgnoreCase(header.getName())
                            && "restore-v1".equals(header.getValue()), "Unexpected header condition on " + path);
                }
                for (var verb : mapping.getMethodsCondition().getMethods()) {
                    for (var type : types) {
                        var route = new Route(verb.name(), "/chronicle" + path, type, !headers.isEmpty());
                        require(handlers.putIfAbsent(route, method.getName()) == null, "Ambiguous " + route);
                    }
                }
            }
        }
    }

    void checkRoutes() throws Exception {
        inspect(StudyV4Controller.class);
        inspect(MobileReminderController.class);
        var file = Path.of("generated/domain-contracts/chronicle-domain-contracts.json");
        var contracts = new ObjectMapper().readTree(file.toFile()).required("contracts");
        var sources = new HashSet<String>();
        var uploads = new HashSet<String>();
        var tables = new HashSet<String>();
        for (var platform : List.of("android", "ios")) {
            for (var source : contracts.required(platform + "CollectionSources")) {
                require(sources.add(source.required("id").asText()), "Duplicate source");
                var path = source.required("uploadPath").asText("");
                if (path.isEmpty()) continue;
                require(handlers.containsKey(new Route("POST", path, "application/json")), "Missing JSON POST " + path);
                uploads.add(source.get("id").asText());
                tables.add(source.required("table").asText());
            }
        }
        require(sources.size() == 44 && uploads.size() == 37, "Changed source or upload inventory");
        var families = new HashSet<String>();
        tables.add("DEVICES");
        for (var family : contracts.required("fixtureRegistry").required("families")) {
            var name = family.required("family").asText();
            var table = family.required("backendTable").asText();
            boolean mapped = switch (name) {
                case "android-release-diagnostics" -> table.equals("release_spans");
                case "android-upload-diagnostics", "ios-upload-diagnostics" -> table.equals("upload_diagnostics");
                default -> tables.contains(table);
            };
            require(families.add(name) && mapped,
                    "Unmapped or duplicate family " + name);
        }
        require(families.size() == 27 && families.containsAll(Set.of(
                "android-release-diagnostics", "android-upload-diagnostics", "ios-upload-diagnostics")),
                "Changed family inventory");
        require("uploadDiagnosticsV4".equals(handlers.get(
                new Route("POST", BASE + "/android/upload-diagnostics", "application/json"))), "Missing Android upload diagnostics");
        require("uploadAndroidReleaseDiagnosticsV4".equals(handlers.get(
                new Route("POST", BASE + "/android/release-diagnostics", "application/json"))), "Missing Android release diagnostics");
        require("uploadIosDiagnosticsV4".equals(handlers.get(
                new Route("POST", BASE + "/ios/upload-diagnostics", "application/json"))), "Missing iOS upload diagnostics");
        require(handlers.containsKey(new Route("POST", BASE + "/enroll", "application/json")), "Missing enrollment");
        for (var platform : List.of("android", "ios")) {
            var path = BASE + "/" + platform + "/collection-ack";
            var report = platform.equals("android") ? "reportCollectionAcknowledgmentV4" : "reportCollectionAcknowledgmentIosV4";
            var restore = platform.equals("android") ? "restoreAndroidDecisionV4" : "restoreIosDecisionV4";
            require(report.equals(handlers.get(new Route("POST", path, "application/json"))), "Missing report " + path);
            require(restore.equals(handlers.get(new Route("POST", path, "application/json", true))), "Missing restore " + path);
        }
        require(handlers.keySet().stream().filter(Route::restore).count() == 2, "Unexpected restore route");
        for (var path : List.of("/enrollment-preview", "/status"))
            require(handlers.containsKey(new Route("GET", BASE + path, "")), "Missing " + path);
        var sensor = BASE + "/android/sensors/receipt";
        require("uploadAndroidSensorDataReceiptV4".equals(handlers.get(new Route("POST", sensor, "application/json"))),
                "Missing JSON sensor receipt handler");
        require("uploadAndroidSensorBurstsV4".equals(handlers.get(new Route("POST", sensor, "application/x-protobuf"))),
                "Missing protobuf sensor receipt handler");
        require("uploadIosBatteryProtobufV4".equals(handlers.get(new Route("POST", BASE + "/ios/battery", "application/x-protobuf"))),
                "Missing protobuf iOS battery receipt handler");
        System.out.println("Checked " + families.size() + " fixture families and " + uploads.size() + " upload sources.");
        System.out.println("Spring mappings cover enrollment, status, report and restore acknowledgments, diagnostics,"
                + " and both sensor and iOS battery media types.");
    }

    static void checkResources(Path jar) throws Exception {
        var db = Path.of("chronicle-server/src/main/resources/db");
        try (var server = new JarFile(jar.toFile())) {
            var expected = new HashSet<String>();
            var changed = new TreeSet<String>();
            for (var dir : Set.of("migration", "storage", "storage-bootstrap", "storage-preflight", "storage-transition")) {
                try (var files = Files.list(db.resolve(dir))) {
                    for (var file : files.toList()) {
                        if (file.getFileName().toString().endsWith(".md")) continue;
                        var name = "db/" + db.relativize(file);
                        var entry = server.getJarEntry(name);
                        if (entry == null) {
                            changed.add(name);
                            continue;
                        }
                        try (var data = server.getInputStream(entry)) {
                            if (!Arrays.equals(data.readAllBytes(), Files.readAllBytes(file))) changed.add(name);
                        }
                        expected.add(name);
                    }
                }
            }
            server.stream().filter(e -> !e.isDirectory()).map(e -> e.getName())
                    .filter(name -> name.startsWith("db/") && name.endsWith(".sql") && !expected.contains(name))
                    .forEach(changed::add);
            require(changed.isEmpty(), "Database resource drift " + changed);
            System.out.println(expected.size() + " database resources match this checkout. Installation and conversion remain untested.");
        }
    }

    public static void main(String[] args) throws Exception {
        var jar = Path.of(StudyV4Controller.class.getProtectionDomain().getCodeSource().getLocation().toURI());
        require(Files.isRegularFile(jar) && jar.getParent().endsWith("lib"), "Use the installed server JAR");
        var digest = MessageDigest.getInstance("SHA-256").digest(Files.readAllBytes(jar));
        System.out.println(jar.getFileName() + " SHA-256 " + HexFormat.of().formatHex(digest));
        new StorageRuntimeRoutes().checkRoutes();
        checkResources(jar);
    }
}
