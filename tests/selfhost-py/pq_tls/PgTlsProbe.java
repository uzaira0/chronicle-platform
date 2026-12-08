import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.ResultSet;
import java.util.Properties;

/** Connects with the backend image's pgjdbc and JVM, verify-full, and prints the session's TLS version and cipher. */
public final class PgTlsProbe {
    public static void main(String[] args) throws Exception {
        Properties properties = new Properties();
        properties.setProperty("user", args[1]);
        properties.setProperty("password", System.getenv("PGPASSWORD"));
        properties.setProperty("sslmode", "verify-full");
        properties.setProperty("sslrootcert", args[2]);
        try (Connection connection = DriverManager.getConnection(args[0], properties);
             ResultSet row = connection.createStatement().executeQuery(
                 "SELECT version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid()")) {
            row.next();
            System.out.println("jdbc " + System.getProperty("java.version") + " " + row.getString(1) + " " + row.getString(2));
        }
    }
}
