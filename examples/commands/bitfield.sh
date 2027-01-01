set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/Control.java" <<'JAVA'
import org.apache.commons.lang3.BitField;
class Control {
  public static void main(String[] args) {
    int actual = new BitField(0x3F80).clear(-1);
    if (actual != 0xFFFFC07F) throw new AssertionError(Integer.toHexString(actual));
  }
}
JAVA
javac -d "$tmp" src/main/java/org/apache/commons/lang3/BitField.java "$tmp/Control.java"
java -cp "$tmp" Control
